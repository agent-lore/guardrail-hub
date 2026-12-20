"""Budget and exception ledger: every change to an accepted limit in a repo's history.

Budgets and exceptions are hand-edited, so their git history is the
meta-metric: a key that keeps getting raised is a weak ratchet (or a wrong
budget), and a falling one is locked-in improvement. Since kit 1.7 a finding
is accepted by one file under ``docs/architecture-exceptions/``, so the ledger
reads those files (and any inline ``[[exceptions]]``) as well as ``[budgets]``.
Mined from first-parent history of the default branch.
"""

from __future__ import annotations

import datetime
import tomllib
from typing import Any, Literal

from guardrail_hub import gitio
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.models import BudgetEvent, RepoEntry

ARCHITECTURE_PATH = "docs/architecture.toml"
EXCEPTIONS_DIR = "docs/architecture-exceptions"

# key -> accepted value; an exception without a numeric limit maps to None.
Limits = dict[str, int | None]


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


def _exception_limits(tables: list[Any]) -> Limits:
    """``metric: target`` -> limit for every well-formed exception table."""
    limits: Limits = {}
    for table in tables:
        if not isinstance(table, dict):
            continue
        metric, target = table.get("metric"), table.get("target")
        if isinstance(metric, str) and isinstance(target, str):
            limit = table.get("limit")
            limits[f"{metric}: {target}"] = limit if _is_int(limit) else None
    return limits


def _exception_tables(entry: RepoEntry, sha: str) -> list[Any]:
    """The exception files present at one commit; unreadable files are skipped."""
    try:
        paths = gitio.tree_files(entry.path, sha, exceptions_path(entry))
    except RepoAccessError:
        return []
    tables: list[Any] = []
    for path in paths:
        if not path.endswith(".toml"):
            continue
        try:
            tables.append(tomllib.loads(gitio.show_file(entry.path, sha, path)))
        except (RepoAccessError, tomllib.TOMLDecodeError):
            continue
    return tables


def _limits_at(entry: RepoEntry, sha: str) -> tuple[Limits, Limits] | None:
    """``(budgets, exceptions)`` at one commit, or None when architecture.toml is
    unreadable or malformed there (that commit is skipped, not a break)."""
    try:
        raw = tomllib.loads(gitio.show_file(entry.path, sha, architecture_path(entry)))
    except (RepoAccessError, tomllib.TOMLDecodeError):
        return None
    budgets = raw.get("budgets", {})
    if not isinstance(budgets, dict):
        return None
    inline = raw.get("exceptions", [])
    tables = (list(inline) if isinstance(inline, list) else []) + _exception_tables(entry, sha)
    numeric: Limits = {key: value for key, value in budgets.items() if _is_int(value)}
    return numeric, _exception_limits(tables)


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
    (adopting the kit is not an "event"); malformed or missing snapshots are
    skipped, matching the metric history walker.
    """
    events: list[BudgetEvent] = []
    previous: tuple[Limits, Limits] | None = None
    log = gitio.first_parent_log(entry.path, ref, architecture_path(entry), exceptions_path(entry))
    for sha, date_str in log:
        current = _limits_at(entry, sha)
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
