"""Per-function test coverage, read from the git notes a repo's CI publishes.

Whether the tests execute a function decides how safe it is to refactor, and
the hub cannot find out by itself: it never runs a monitored repo's code. A
repo that opts in has its CI attach the counts to each mainline commit as a
git note (the kit's ``scripts/coverage_evidence.py publish``), under
``gitio.EVIDENCE_NOTES``. Nothing is committed to the tree, so the measurement
of a commit stays a function of its tree and this is joined on when asked for.

A note describes the commit it is attached to. For a newer measured commit its
figures are quoted only for a file that has not changed since; for one that
has, the answer is ``stale`` and carries no figures. The note is data from the
repo: it is size-bounded and shape-checked, and one that fails is ``invalid``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from guardrail_hub import gitio
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.models import RepoEntry

FORMAT = 1
MAX_BYTES = 2_000_000
# How far back along the mainline the newest note is looked for.
LOOKBACK = 200

State = Literal["measured", "stale", "unreported", "missing", "invalid"]
_COUNTS = ("lines", "branches")


@dataclass(frozen=True)
class Report:
    """The newest published coverage at or before a measured commit."""

    commit: str  # the commit the tests ran on
    behind: int  # mainline commits from it to the measured one
    tool: str = ""
    files: Mapping[str, Any] = field(default_factory=dict)
    error: str = ""  # why the note cannot be used ("": it can)


@dataclass(frozen=True)
class FileCoverage:
    """What is known about the tests' coverage of one file at the measured commit."""

    state: State
    commit: str = ""
    behind: int = 0
    tool: str = ""
    # The file's own counts and its functions', by name within the module.
    counts: Mapping[str, Any] = field(default_factory=dict)
    error: str = ""

    def function(self, name: str) -> Mapping[str, Any] | None:
        """One function's counts (None: no figures, or the run did not report it)."""
        return (self.counts.get("functions") or {}).get(name)


def notes_ref(subdir: str) -> str:
    """The ref one kit instance's coverage is published on (the kit's naming)."""
    where = subdir.strip("/")
    return gitio.EVIDENCE_NOTES + (f"in/{where}/coverage" if where else "coverage")


def _pair(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(type(n) is int for n in value)
        and 0 <= value[0] <= value[1]
    )


def _counted(row: object) -> bool:
    """Whether ``row`` holds covered/total pairs and nothing else under those names."""
    return isinstance(row, dict) and all(_pair(row[key]) for key in _COUNTS if key in row)


def _valid(files: object) -> bool:
    if not isinstance(files, dict):
        return False
    for entry in files.values():
        functions = entry.get("functions", {}) if isinstance(entry, dict) else None
        if not _counted(entry) or not isinstance(functions, dict):
            return False
        if not all(_counted(row) for row in functions.values()):
            return False
    return True


def parse(commit: str, behind: int, raw: bytes) -> Report:
    """A note's content as a report, or one that says why it is not evidence."""
    try:
        note = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # nesting too deep to parse is not a ValueError
        return Report(commit, behind, error="the note is not JSON")
    if not isinstance(note, dict) or note.get("format") != FORMAT:
        return Report(commit, behind, error=f"the note is not coverage in format {FORMAT}")
    if not _valid(note.get("files")):
        return Report(commit, behind, error="the note's counts are not covered/total pairs")
    return Report(commit, behind, str(note.get("tool") or "")[:80], note["files"])


def newest(entry: RepoEntry, measured: str) -> Report | None:
    """The newest note on the mainline at or before ``measured`` (None: there is none)."""
    notes = gitio.note_blobs(entry.path, notes_ref(entry.subdir))
    if not notes:
        return None
    mainline = gitio.mainline_subjects(entry.path, measured, LOOKBACK)
    for behind, (commit, *_) in enumerate(mainline):
        blob = notes.get(commit)
        if blob is None:
            continue
        if gitio.blob_size(entry.path, blob) > MAX_BYTES:
            return Report(commit, behind, error=f"the note is over {MAX_BYTES} bytes")
        return parse(commit, behind, gitio.blob_bytes(entry.path, blob))
    return None


def _unchanged(entry: RepoEntry, path: str, then: str, now: str) -> bool:
    in_repo = f"{entry.subdir.strip('/')}/{path}" if entry.subdir else path
    before = gitio.tree_blobs(entry.path, then, in_repo)
    return bool(before) and before == gitio.tree_blobs(entry.path, now, in_repo)


def _for_path(entry: RepoEntry, report: Report | None, measured: str, path: str) -> FileCoverage:
    if report is None:
        return FileCoverage("missing")
    known = FileCoverage("measured", report.commit, report.behind, report.tool)
    if report.error:
        return replace(known, state="invalid", error=report.error)
    if report.behind and not _unchanged(entry, path, report.commit, measured):
        return replace(known, state="stale")
    counts = report.files.get(path)
    if counts is None:
        return replace(known, state="unreported")
    return replace(known, counts=counts)


def for_files(entry: RepoEntry, measured: str, paths: list[str]) -> dict[str, FileCoverage]:
    """Coverage of each of ``paths`` (relative to the kit instance) at ``measured``.

    A repo that cannot be read gives ``invalid`` with git's reason, never an
    exception: what the hub knows about the code does not depend on this.
    """
    try:
        report = newest(entry, measured)
        return {path: _for_path(entry, report, measured, path) for path in paths}
    except RepoAccessError as exc:
        return {path: FileCoverage("invalid", error=str(exc)) for path in paths}
