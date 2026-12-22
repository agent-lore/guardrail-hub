"""Bring an installed kit up to the canonical one, in the working copy only.

``apply`` ports the kit into a repo that has none and refuses to touch one that
has. This is the other half: a repo that already holds a kit, on an older
version. Three rules keep it safe to run across a fleet:

* A kit file is replaced only when its content is a **known canonical state**:
  this kit version or an earlier one, compared the way drift compares (by
  normalized AST, so a reformatted port still matches). Anything else was
  edited in that repo, and is refused, never overwritten. One whose logic is
  already this version's is not touched at all, so a kit change to comments,
  docstrings or layout alone does not reach a repo that has the file.
* ``docs/architecture.toml`` is migrated as text, so the comments and the order
  a repo wrote survive. Only keys the kit has removed are deleted.
* Nothing is committed, pushed or run. The hub never executes a monitored
  repo's code: the report names the checks to run there.

It writes only regular files in place, in a working copy whose state git
already holds: a path with an uncommitted change (a deletion, an untracked or
an ignored file included), one reached through a symbolic link, or one
something else occupies is refused.

``kit_history.json`` is the record of canonical states: for each kit file,
the digest of every content it has had on this repo's mainline.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

_TABLE = re.compile(r"^\s*\[\[?([^\]]*)\]")
_KEY = re.compile(r"""^\s*["']?([A-Za-z0-9_-]+)["']?\s*=""")
_COMMENT = re.compile(r"^([ \t]*)#")
_OWNED = ("budgets", "policies")


@dataclass(frozen=True)
class Migrated:
    """``architecture.toml`` after the migrations: what changed, and what was left to a person.

    ``data`` is what ``text`` is meant to parse to. Each step edits both, and
    ``migrate`` refuses a result where they disagree.
    """

    text: str
    data: dict[str, Any]
    notes: tuple[str, ...] = ()
    undecided: tuple[str, ...] = ()


def _table(data: dict[str, Any], name: str) -> dict[str, Any]:
    found = data.get(name, {})
    return found if isinstance(found, dict) else {}


def _without(data: dict[str, Any], doomed: set[str]) -> dict[str, Any]:
    """``data`` with the ``doomed`` keys gone from the tables the kit owns: what the text edit means."""
    return {
        name: {key: value for key, value in table.items() if key not in doomed}
        if name in _OWNED and isinstance(table, dict)
        else table
        for name, table in data.items()
    }


def _column(lead: str) -> int:
    """Where the text after ``lead`` starts on screen: a tab reaches the next multiple of eight."""
    return len(lead[: len(lead) - len(lead.lstrip(" \t"))].expandtabs())


def _entries(text: str) -> Iterator[tuple[str, str, str]]:
    """The file in pieces of (table, key, text): a line each, a key together with the rest of its comment.

    ``limit = 9  # why`` followed by comment lines indented past the key is
    one piece: those lines carry the comment on, and go when the key goes.
    ``key`` is empty for any other line, and outside the tables the kit owns.
    """
    table, lines = "", text.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        piece = lines[index]
        index += 1
        header, key = _TABLE.match(piece), _KEY.match(piece)
        if header:
            table = re.sub(r"""[\s"']""", "", header.group(1))
        name = key.group(1) if key and table in _OWNED else ""
        start = _column(piece)
        while name and "#" in piece and index < len(lines):
            comment = _COMMENT.match(lines[index])
            if comment is None or _column(comment.group(1)) <= start:
                break
            piece += lines[index]
            index += 1
        yield table, name, piece


def _drop_removed_budgets(migrated: Migrated) -> Migrated:
    """Delete the budget keys the kit removed from ``[budgets]`` and ``[policies]``.

    A removed key that is declared an invariant is left exactly as it is. It
    blocked, and its per-entity replacement blocks only where a gate or its
    own policy says so. Deleting it can turn a blocking rule into an advisory
    one: that is a decision for a person, and the repo's own checks keep
    saying so until it is made.
    """
    removed = engine().REMOVED_BUDGETS
    policies, budgets = _table(migrated.data, "policies"), _table(migrated.data, "budgets")
    invariants = {key for key in removed if policies.get(key) == "invariant"}
    kept, notes = [], list(migrated.notes)
    for table, name, piece in _entries(migrated.text):
        if name in removed and name not in invariants:
            notes.append(
                f"[{table}] {name} deleted: the kit removed this budget, "
                + f"[review] {removed[name]} judges it instead"
            )
            continue
        kept.append(piece)
    # From the parsed file, so a key written inline or dotted is still said.
    undecided = [
        f"{name}: the kit removed this budget, and here it is an invariant. "
        + f"The rule for each {removed[name]} that replaces it may not block "
        + "here, so deleting it may change what blocks. Left as it is: the "
        + "report in the repo says what the replacement does here."
        for name in sorted(invariants & budgets.keys())
    ]
    intended = _without(migrated.data, set(removed) - invariants)
    return Migrated("".join(kept), intended, tuple(notes), (*migrated.undecided, *undecided))


# Each step takes the file as it stands and returns it changed, with one line
# per change. Steps are idempotent: a second run finds nothing to do.
MIGRATIONS: tuple[Callable[[Migrated], Migrated], ...] = (_drop_removed_budgets,)


def migrate(raw: bytes) -> Migrated:
    """``architecture.toml``, as the bytes on disk, brought to what the canonical kit accepts.

    The edit is made on the text, so comments and order survive, and is then
    checked against the change it was meant to make: the result must parse to
    the original with exactly the intended keys gone. A file the line scanner
    misreads (a table written inline, a dotted key, an unusual header) is
    refused, never written with something else missing.
    """
    try:
        text = raw.decode("utf-8")
        migrated = Migrated(text, tomllib.loads(text))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise KitError(f"{ARCHITECTURE_TOML} is not valid TOML; fix it first: {exc}") from exc
    for step in MIGRATIONS:
        migrated = step(migrated)
    try:
        written = tomllib.loads(migrated.text)
    except tomllib.TOMLDecodeError as exc:
        raise KitError(f"migrating {ARCHITECTURE_TOML} would break it: {exc}") from exc
    if written != migrated.data:
        raise KitError(
            f"{ARCHITECTURE_TOML} is written in a way the migration cannot edit safely: its "
            + "result would not be the file with only the kit's removed keys gone. Nothing "
            + "was written. Delete the keys the repo's own report names by hand, then run "
            + "the upgrade again."
        )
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
    obstructed: tuple[str, ...] = ()  # not a regular file in place: each entry says why
    config_notes: tuple[str, ...] = ()
    config_text: str | None = None  # the migrated architecture.toml (None: unchanged)
    undecided: tuple[str, ...] = ()  # config the upgrade will not change without a person

    @property
    def blocked(self) -> bool:
        return bool(self.modified or self.uncommitted or self.obstructed)

    @property
    def writes(self) -> tuple[str, ...]:
        """Every path the upgrade would write, relative to ``root``."""
        version = (VERSION_FILE,) if self.installed != self.target else ()
        config = (ARCHITECTURE_TOML,) if self.config_text is not None else ()
        return (*self.kit_files, *config, *version)

    @property
    def kit_files(self) -> tuple[str, ...]:
        return (*self.replace, *self.add)


def _state(kit_file: KitFile, found: Path) -> str:
    """``same``, ``behind`` (an earlier canonical state) or ``modified``."""
    try:
        content = found.read_text(encoding="utf-8")
        if digest(kit_file.path, content) == digest(kit_file.path, kit_file.source()):
            return "same"
    except (SyntaxError, UnicodeDecodeError):
        return "modified"
    return "behind" if _known(kit_file, content) else "modified"


def _release(version: str) -> tuple[int, ...]:
    """A kit version as numbers to order by (empty: not a version)."""
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError:
        return ()


def _require_older(root: Path, installed: str, target: str) -> None:
    """Refuse unless the repo is known to be on ``target`` or an earlier kit.

    A copy from before the hub recorded versions has no marker and is older
    than every release. A marker that exists and does not hold a version says
    nothing, so it cannot show that this is an upgrade and not a step back:
    a blank one, or one that reads ``pre-hub``, is not the absent one.
    """
    if not (root / VERSION_FILE).is_file():
        return
    if not _release(installed):
        raise KitError(
            f"{VERSION_FILE} under {root} does not hold a kit version ({installed}): restore "
            + "it first, an upgrade must know what it replaces"
        )
    if _release(installed) > _release(target):
        raise KitError(
            f"the kit under {root} is {installed}, newer than this hub's {target}: "
            + "upgrade the hub, an older one must not take a repo back"
        )


def _obstruction(root: Path, path: str) -> str | None:
    """Why ``path`` cannot be written as a regular file in place (None: it can)."""
    destination = root / path
    if destination.resolve() != root.resolve() / path:
        return f"{path} (a symbolic link leads somewhere else)"
    blocker = next((p for p in (destination, *destination.parents) if p.exists()), root)
    if blocker == destination and not destination.is_file():
        return f"{path} (not a regular file)"
    if blocker != destination and not blocker.is_dir():
        return f"{path} ({blocker.relative_to(root).as_posix()} is not a directory)"
    return None


def plan(root: Path) -> Plan:
    """What it takes to bring the kit under ``root`` to the canonical version."""
    config = root / ARCHITECTURE_TOML
    if not root.is_dir() or not gitio.is_git_repo(root):
        raise KitError(f"{root} is not a directory in a git repository")
    if not config.is_file() or not (root / "tests" / "guardrail").is_dir():
        raise KitError(f"no kit is installed under {root}: use `guardrail-hub apply` first")
    installed, target = installed_version(root), kit_version()
    _require_older(root, installed, target)
    states: dict[str, list[str]] = {"same": [], "behind": [], "modified": [], "missing": []}
    for kit_file, found in kit_copies(root):
        if found is None:
            states["missing"].append(kit_file.path)
        else:
            states[_state(kit_file, found)].append(found.relative_to(root).as_posix())
    raw = config.read_bytes()
    migrated = migrate(raw)
    drafted = Plan(
        root=root,
        installed=installed,
        target=target,
        replace=tuple(states["behind"]),
        add=tuple(states["missing"]),
        modified=tuple(states["modified"]),
        config_notes=migrated.notes,
        config_text=migrated.text if migrated.text.encode("utf-8") != raw else None,
        undecided=migrated.undecided,
    )
    # Every path, present or not: git reports a deleted file and ignores one that is new.
    return dataclasses.replace(
        drafted,
        uncommitted=tuple(gitio.uncommitted(root, drafted.writes)),
        obstructed=tuple(filter(None, (_obstruction(root, path) for path in drafted.writes))),
    )


def apply(planned: Plan) -> None:
    """Write the plan into the working copy. Refuses a blocked plan."""
    if planned.blocked:
        raise KitError("refusing to upgrade: the plan is blocked (see what it refuses)")
    by_place = {
        (found.relative_to(planned.root).as_posix() if found else kit_file.path): kit_file
        for kit_file, found in kit_copies(planned.root)
    }
    contents = {path: (kit_root() / by_place[path].path).read_bytes() for path in planned.kit_files}
    if planned.config_text is not None:
        contents[ARCHITECTURE_TOML] = planned.config_text.encode("utf-8")
    if planned.installed != planned.target:
        contents[VERSION_FILE] = (planned.target + "\n").encode("utf-8")
    written: list[str] = []
    try:
        for path, content in contents.items():
            destination = planned.root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
            written.append(path)
    except OSError as exc:
        done = ", ".join(written) or "nothing"
        raise KitError(
            f"the upgrade stopped part way: {exc}. Written before that: {done}. "
            + "Restore the working copy with git before running it again."
        ) from exc


# ── The report ─────────────────────────────────────────────────────────

_NEXT = """\
Nothing was committed, pushed or run. In the repo:
  1. run its formatter and its import sorter over the kit files (`ruff format`, `ruff check
     --select I --fix`): the canonical files are 100 columns wide and sorted for the hub.
     The repo's own ruff settings must leave the kit's imports in the kit's order, or the
     next upgrade refuses the files they move as edited here. A target older than Python
     3.11, or none, takes `tomllib` for a third-party module: set `target-version` to
     py311 or later, or `lint.isort.extra-standard-library = ["tomllib"]`. Set it in the
     repo's config, not on the command line, since its lint runs with the config. An
     isort setting that reorders within a section (`force-sort-within-sections`) moves
     them too: exempt the kit files from the import-order rule there
  2. guardrail-hub drift --repo <name>: a kit file it lists as `differs` was changed by
     step 1, and the next upgrade would refuse it
  3. make check, make diagrams, make metrics-diff CHECK=1
  4. review the diff, commit, open the pull request
A kit file whose logic was already this version's is left as the repo has it: its comments
and line breaks stay the repo's, so a long line an older kit put there is still there.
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
            + "the canonical kit; then run the upgrade again. Where only the imports moved, "
            + "the repo's import sorter orders them differently from the kit: a ruff target "
            + "older than Python 3.11 is one cause (it moves `tomllib`), an isort setting "
            + "such as `force-sort-within-sections` is another."
        )
    if planned.obstructed:
        lines += _listed(
            "REFUSED, the upgrade writes only regular files in place", planned.obstructed
        )
    if planned.uncommitted:
        lines += _listed(
            "REFUSED, uncommitted changes in files the upgrade writes", planned.uncommitted
        )
        lines.append(
            "  Commit, stash or move them aside first, so the upgrade is its own reviewable "
            + "diff. An untracked or ignored file counts: git holds no copy of it."
        )
    if applied:
        lines += ["", _NEXT.rstrip()]
    return "\n".join(lines) + "\n"
