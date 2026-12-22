"""Bring an installed kit up to the canonical one, in the working copy only.

``apply`` ports the kit into a repo that has none and refuses to touch one that
has. This is the other half: a repo that already holds a kit, on an older
version. Three rules keep it safe to run across a fleet:

* A kit file is replaced only when its content is a **known canonical state**:
  this kit version or an earlier one, compared the way drift compares (by
  normalized AST, so a reformatted port still matches). Anything else was
  edited in that repo, and is refused, never overwritten.
* ``docs/architecture.toml`` is migrated as text, so the comments and the order
  a repo wrote survive. Only keys the kit has removed are deleted.
* Nothing is committed, pushed or run. The hub never executes a monitored
  repo's code: the report names the checks to run there.

``kit_history.json`` is the record of canonical states: for each kit file,
the digest of every content it has had on this repo's mainline.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from guardrail_hub import gitio
from guardrail_hub.drift import installed_version, kit_copies, normalized_ast_dump
from guardrail_hub.errors import KitError
from guardrail_hub.installer import ARCHITECTURE_TOML, VERSION_FILE
from guardrail_hub.kit import KitFile, engine, kit_root, kit_version, load_manifest

HISTORY_FILE = Path(__file__).with_name("kit_history.json")


# ── Canonical states ───────────────────────────────────────────────────


def digest(path: str, text: str) -> str:
    """What identifies a kit file's content: its logic for Python, its bytes otherwise."""
    subject = normalized_ast_dump(text) if path.endswith(".py") else text
    return hashlib.sha256(subject.encode("utf-8")).hexdigest()[:16]


def _history() -> dict[str, frozenset[str]]:
    recorded = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    return {path: frozenset(digests) for path, digests in recorded.items()}


def _known(kit_file: KitFile, content: str) -> bool:
    """Whether ``content`` is a state this kit file has had on the hub's mainline."""
    try:
        found = digest(kit_file.path, content)
    except SyntaxError:
        return False
    return any(found in _history().get(path, ()) for path in (kit_file.path, *kit_file.alt_paths))


def unrecorded() -> list[str]:
    """Kit files whose current content is missing from the history (a kit change not recorded)."""
    return [f.path for f in load_manifest() if not _known(f, f.source())]


def record() -> list[str]:
    """Add the canonical kit's current state to the history; returns the paths added."""
    added = unrecorded()
    recorded = {path: set(digests) for path, digests in _history().items()}
    for kit_file in load_manifest():
        recorded.setdefault(kit_file.path, set()).add(digest(kit_file.path, kit_file.source()))
    HISTORY_FILE.write_text(
        json.dumps({path: sorted(recorded[path]) for path in sorted(recorded)}, indent=1) + "\n",
        encoding="utf-8",
    )
    return added


# ── Config migrations ──────────────────────────────────────────────────

_TABLE = re.compile(r"^\s*\[\[?\s*([^\]\s]+)\s*\]\]?")
_KEY = re.compile(r"""^\s*["']?([A-Za-z0-9_-]+)["']?\s*=""")


@dataclass(frozen=True)
class Migrated:
    """``architecture.toml`` after the migrations: what changed, and what was left to a person."""

    text: str
    notes: tuple[str, ...] = ()
    undecided: tuple[str, ...] = ()


def _invariants(text: str) -> set[str]:
    """The keys ``[policies]`` declares invariant (none when the file does not parse)."""
    try:
        policies = tomllib.loads(text).get("policies", {})
    except tomllib.TOMLDecodeError:
        return set()
    if not isinstance(policies, dict):
        return set()
    return {key for key, mode in policies.items() if mode == "invariant"}


def _drop_removed_budgets(migrated: Migrated) -> Migrated:
    """Delete the budget keys the kit removed from ``[budgets]`` and ``[policies]``.

    A removed key that is declared an invariant is left exactly as it is. It
    blocked, and its per-entity replacement blocks only where a gate or its
    own policy says so. Deleting it can turn a blocking rule into an advisory
    one: that is a decision for a person, and the repo's own checks keep
    saying so until it is made.
    """
    removed, invariants = engine().REMOVED_BUDGETS, _invariants(migrated.text)
    table, kept = "", []
    notes, undecided = list(migrated.notes), list(migrated.undecided)
    for line in migrated.text.splitlines(keepends=True):
        header, key = _TABLE.match(line), _KEY.match(line)
        if header:
            table = header.group(1)
        name = key.group(1) if key and table in ("budgets", "policies") else ""
        if name in removed and name in invariants:
            if table == "budgets":
                undecided.append(
                    f"{name}: the kit removed this budget, and here it is an invariant. "
                    + f"The rule for each {removed[name]} that replaces it may not block "
                    + "here, so deleting it may change what blocks. Left as it is: the "
                    + "report in the repo says what the replacement does here."
                )
        elif name in removed:
            notes.append(
                f"[{table}] {name} deleted: the kit removed this budget, "
                + f"[review] {removed[name]} judges it instead"
            )
            continue
        kept.append(line)
    return Migrated("".join(kept), tuple(notes), tuple(undecided))


# Each step takes the file as it stands and returns it changed, with one line
# per change. Steps are idempotent: a second run finds nothing to do.
MIGRATIONS: tuple[Callable[[Migrated], Migrated], ...] = (_drop_removed_budgets,)


def migrate(text: str) -> Migrated:
    """``architecture.toml`` brought to what the canonical kit accepts."""
    migrated = Migrated(text)
    for step in MIGRATIONS:
        migrated = step(migrated)
    if migrated.text != text:
        try:
            tomllib.loads(migrated.text)
        except tomllib.TOMLDecodeError as exc:
            raise KitError(f"migrating {ARCHITECTURE_TOML} would break it: {exc}") from exc
    return migrated


# ── The plan for one repo ──────────────────────────────────────────────


@dataclass(frozen=True)
class Plan:
    """What upgrading one kit instance would do. Nothing is written to make it."""

    root: Path
    installed: str
    target: str
    replace: tuple[str, ...] = ()  # on an earlier canonical state: safe to replace
    add: tuple[str, ...] = ()  # kit files the repo does not have yet
    modified: tuple[str, ...] = ()  # edited in the repo: refused
    uncommitted: tuple[str, ...] = ()  # the working copy has changes the upgrade would mix with
    config_notes: tuple[str, ...] = ()
    config_text: str | None = None  # the migrated architecture.toml (None: unchanged)
    undecided: tuple[str, ...] = ()  # config the upgrade will not change without a person

    @property
    def blocked(self) -> bool:
        return bool(self.modified or self.uncommitted)

    @property
    def writes(self) -> tuple[str, ...]:
        """Every path the upgrade would write, relative to ``root``."""
        version = (VERSION_FILE,) if self.installed != self.target else ()
        config = (ARCHITECTURE_TOML,) if self.config_text is not None else ()
        return (*self.replace, *self.add, *config, *version)


def _state(kit_file: KitFile, found: Path) -> str:
    """``same``, ``behind`` (an earlier canonical state) or ``modified``."""
    content = found.read_text(encoding="utf-8")
    try:
        if digest(kit_file.path, content) == digest(kit_file.path, kit_file.source()):
            return "same"
    except SyntaxError:
        return "modified"
    return "behind" if _known(kit_file, content) else "modified"


def plan(root: Path) -> Plan:
    """What it takes to bring the kit under ``root`` to the canonical version."""
    config = root / ARCHITECTURE_TOML
    if not root.is_dir() or not gitio.is_git_repo(root):
        raise KitError(f"{root} is not a directory in a git repository")
    if not config.is_file() or not (root / "tests" / "guardrail").is_dir():
        raise KitError(f"no kit is installed under {root}: use `guardrail-hub apply` first")
    states: dict[str, list[str]] = {"same": [], "behind": [], "modified": [], "missing": []}
    for kit_file, found in kit_copies(root):
        if found is None:
            states["missing"].append(kit_file.path)
        else:
            states[_state(kit_file, found)].append(found.relative_to(root).as_posix())
    text = config.read_text(encoding="utf-8")
    migrated = migrate(text)
    drafted = Plan(
        root=root,
        installed=installed_version(root),
        target=kit_version(),
        replace=tuple(states["behind"]),
        add=tuple(states["missing"]),
        modified=tuple(states["modified"]),
        config_notes=migrated.notes,
        config_text=migrated.text if migrated.text != text else None,
        undecided=migrated.undecided,
    )
    existing = [path for path in drafted.writes if (root / path).exists()]
    return Plan(**{**drafted.__dict__, "uncommitted": tuple(gitio.uncommitted(root, existing))})


def apply(planned: Plan) -> None:
    """Write the plan into the working copy. Refuses a blocked plan."""
    if planned.blocked:
        raise KitError("refusing to upgrade: the plan is blocked (see `modified`, `uncommitted`)")
    by_place = {
        (found.relative_to(planned.root).as_posix() if found else kit_file.path): kit_file
        for kit_file, found in kit_copies(planned.root)
    }
    for path in (*planned.replace, *planned.add):
        destination = planned.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kit_root() / by_place[path].path, destination)
    if planned.config_text is not None:
        (planned.root / ARCHITECTURE_TOML).write_text(planned.config_text, encoding="utf-8")
    if planned.installed != planned.target:
        (planned.root / VERSION_FILE).write_text(planned.target + "\n", encoding="utf-8")


# ── The report ─────────────────────────────────────────────────────────

_NEXT = """\
Nothing was committed, pushed or run. In the repo:
  1. run its formatter if it reformats kit files (the canonical files are 100 columns wide)
  2. make check, make diagrams, make metrics-diff CHECK=1
  3. review the diff, commit, open the pull request
"""


def _listed(title: str, paths: tuple[str, ...]) -> list[str]:
    return [f"  {title}:", *(f"    {path}" for path in paths)] if paths else []


def describe(name: str, planned: Plan, *, applied: bool) -> str:
    """The plan as a person reads it, and what to do next."""
    settled = not (planned.writes or planned.blocked or planned.undecided)
    if planned.installed == planned.target and settled:
        return f"{name}: kit {planned.target}, nothing to do\n"
    verb = "upgraded" if applied else "would upgrade"
    lines = [f"{name}: {verb} kit {planned.installed} -> {planned.target} in {planned.root}"]
    lines += _listed("replace (on an earlier kit version)", planned.replace)
    lines += _listed("add (new in the kit)", planned.add)
    lines += _listed(f"migrate {ARCHITECTURE_TOML}", planned.config_notes)
    lines += _listed("LEFT FOR A DECISION, not changed", planned.undecided)
    if planned.modified:
        lines += _listed(
            "REFUSED, edited in this repo (logic matches no kit version)", planned.modified
        )
        lines.append(
            "  Restore these from the kit version the repo is on, or move the change into "
            + "the canonical kit; then run the upgrade again."
        )
    if planned.uncommitted:
        lines += _listed(
            "REFUSED, uncommitted changes in files the upgrade writes", planned.uncommitted
        )
        lines.append("  Commit or stash them first, so the upgrade is its own reviewable diff.")
    if applied:
        lines += ["", _NEXT.rstrip()]
    return "\n".join(lines) + "\n"
