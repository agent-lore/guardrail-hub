"""Budget and exception ledger: every change to an accepted limit in a repo's history.

Budgets and exceptions are hand-edited, so their git history is the
meta-metric: a key that keeps getting raised is a weak ratchet (or a wrong
budget), and a falling one is locked-in improvement. Since kit 1.7 a finding
is accepted by one file under ``docs/architecture-exceptions/``, so the ledger
reads those files (and any inline ``[[exceptions]]``) as well as ``[budgets]``.
Mined from first-parent history of the default branch.

Files are read the way the kit reads them: direct children ending in
``.toml``, UTF-8. Each blob is parsed once per scan, by object id. A file that
cannot be read at some commit is a gap, not a deletion: its last readable
state carries over, so ``100 -> unreadable -> 110`` is one raise.
"""

from __future__ import annotations

import datetime
import tomllib
from dataclasses import dataclass, field
from typing import Any, Literal

from guardrail_hub import gitio
from guardrail_hub.models import BudgetEvent, RepoEntry

ARCHITECTURE_PATH = "docs/architecture.toml"
EXCEPTIONS_DIR = "docs/architecture-exceptions"

# key -> accepted value; an exception without a numeric limit maps to None.
Limits = dict[str, int | None]
# One exception file, parsed: ("metric: target", limit).
Entry = tuple[str, int | None]


def _scoped(entry: RepoEntry, rel: str) -> str:
    return f"{entry.subdir}/{rel}" if entry.subdir else rel


def architecture_path(entry: RepoEntry) -> str:
    """Repo-relative path of architecture.toml (subdir-aware for monorepos)."""
    return _scoped(entry, ARCHITECTURE_PATH)


def exceptions_path(entry: RepoEntry) -> str:
    """Repo-relative path of the one-file-per-exception directory."""
    return _scoped(entry, EXCEPTIONS_DIR)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _exception_entry(table: Any) -> Entry | None:
    if not isinstance(table, dict):
        return None
    metric, target, limit = table.get("metric"), table.get("target"), table.get("limit")
    if not (isinstance(metric, str) and isinstance(target, str)):
        return None
    return f"{metric}: {target}", limit if _is_int(limit) else None


def _inline_exceptions(arch: dict[str, Any]) -> Limits:
    """``[[exceptions]]`` written in architecture.toml itself (the pre-1.7 form)."""
    inline = arch.get("exceptions", [])
    entries = map(_exception_entry, inline if isinstance(inline, list) else [])
    return dict(entry for entry in entries if entry is not None)


def _toml(raw: bytes) -> dict[str, Any] | None:
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _split_listing(
    listing: list[tuple[str, str]], arch_rel: str
) -> tuple[str | None, list[tuple[str, str]]]:
    """architecture.toml's blob id, and the exception files (``*.toml``) beside it."""
    arch_oid = next((oid for path, oid in listing if path == arch_rel), None)
    files = [(path, oid) for path, oid in listing if path != arch_rel and path.endswith(".toml")]
    return arch_oid, files


def _numeric_budgets(arch: dict[str, Any] | None) -> Limits | None:
    """The integer ``[budgets]`` values, or None when the table is unusable."""
    budgets = arch.get("budgets") if arch else None
    if not isinstance(budgets, dict):
        return None
    return {key: value for key, value in budgets.items() if _is_int(value)}


@dataclass
class _Scan:
    """One history walk: parsed blobs by object id, and the last readable files."""

    entry: RepoEntry
    blobs: dict[str, Any] = field(default_factory=dict)
    files: dict[str, Entry] = field(default_factory=dict)

    def parsed(self, oid: str) -> dict[str, Any] | None:
        """The TOML in one blob (None: it does not parse). Raises
        RepoAccessError where git cannot give the blob: that is no verdict on
        the file, and a walk that left it out would compare the wrong commits."""
        if oid not in self.blobs:
            self.blobs[oid] = _toml(gitio.blob_bytes(self.entry.path, oid))
        return self.blobs[oid]

    def exception_files(self, listing: list[tuple[str, str]]) -> dict[str, Entry]:
        """The exception files at one commit; one that does not parse keeps its last state."""
        files: dict[str, Entry] = {}
        for path, oid in listing:
            parsed = _exception_entry(self.parsed(oid)) or self.files.get(path)
            if parsed is not None:
                files[path] = parsed
        return files

    def limits_at(self, sha: str) -> tuple[Limits, Limits] | None:
        """``(budgets, exceptions)`` at one commit, or None when architecture.toml is
        absent or does not parse there (that commit is skipped, not a break).
        Raises RepoAccessError where git cannot read the commit."""
        arch_rel = architecture_path(self.entry)
        listing = gitio.tree_blobs(
            self.entry.path, sha, arch_rel, exceptions_path(self.entry) + "/"
        )
        arch_oid, exception_blobs = _split_listing(listing, arch_rel)
        arch = self.parsed(arch_oid) if arch_oid else None
        budgets = _numeric_budgets(arch)
        if arch is None or budgets is None:
            return None
        self.files = self.exception_files(exception_blobs)
        return budgets, {**_inline_exceptions(arch), **dict(self.files.values())}


def _changes(
    before: Limits,
    after: Limits,
    source: Literal["budget", "exception"],
    sha: str,
    date: datetime.date,
) -> list[BudgetEvent]:
    events: list[BudgetEvent] = []
    change: Literal["", "added", "removed", "changed"]
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if key not in before:
            change = "added"
        elif key not in after:
            change = "removed"
        elif old == new:
            continue
        elif old is None or new is None:
            change = "changed"  # an exception gained or lost its numeric limit
        else:
            change = ""  # a numeric raise or lower
        events.append(
            BudgetEvent(key=key, old=old, new=new, sha=sha, date=date, source=source, change=change)
        )
    return events


def mine_ledger(entry: RepoEntry, ref: str) -> tuple[BudgetEvent, ...]:
    """One BudgetEvent per budget or exception change between mainline commits.

    The first commit with a parseable architecture.toml is the baseline
    (adopting the kit is not an "event"); commits where it is absent or does
    not parse are skipped, matching the metric history walker. Raises
    RepoAccessError where git cannot read a commit of the walk: a ledger that
    left one out would report a change that was made and undone as no change.
    """
    scan = _Scan(entry)
    events: list[BudgetEvent] = []
    previous: tuple[Limits, Limits] | None = None
    log = gitio.first_parent_log(entry.path, ref, architecture_path(entry), exceptions_path(entry))
    for sha, date_str in log:
        current = scan.limits_at(sha)
        if current is None:
            continue
        if previous is not None:
            date = datetime.date.fromisoformat(date_str)
            events += _changes(previous[0], current[0], "budget", sha, date)
            events += _changes(previous[1], current[1], "exception", sha, date)
        previous = current
    return tuple(events)


def raise_counts(events: tuple[BudgetEvent, ...]) -> dict[str, int]:
    """Raises per budget key or exception — high counts mark weak ratchets."""
    counts: dict[str, int] = {}
    for event in events:
        if event.kind == "raise":
            counts[event.key] = counts.get(event.key, 0) + 1
    return counts
