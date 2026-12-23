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
# A note's own words for its tool and for the tests that ran: labels, kept short.
TOOL_SHOWN = 80
TESTS_SHOWN = 120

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
    tests: str = ""  # which tests ran, in the repo's words ("": it did not say)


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
    # Which tests ran. A run need not hold every test the repo has, so a line
    # these did not run may still be run by a suite left out of it.
    tests: str = ""

    def function(self, name: str, line: int | None, repeated: bool) -> Mapping[str, Any] | None:
        """The counts of the function ``name`` (as written in the module) that
        starts on ``line``. None: no figures, or none that are surely its own.

        A name can be defined more than once in a file (``@overload`` stubs
        and their implementation, a property and its setter): ``repeated``
        says this one is. coverage.py keys a second definition
        ``name@<line>``, and before 7.18 reported one entry for them all. So
        the start line decides wherever the report has one, and the name
        alone is trusted only for a name defined once, in a report without
        lines.
        """
        functions = self.counts.get("functions") or {}
        rows = [counts for key, counts in functions.items() if _is_named(key, name)]
        by_line = {counts["line"]: counts for counts in rows if "line" in counts}
        if by_line:
            return by_line.get(line)
        return rows[0] if len(rows) == 1 and not repeated else None


def _is_named(key: str, name: str) -> bool:
    """Whether a report's ``key`` is the function ``name``: the name itself,
    or with the ``@<line>`` a second definition carries.

    Only that suffix is cut. A C++ function is keyed by its signature, which
    can hold an ``@`` of its own (a default argument ``char mark = '@'``).
    """
    line = key.removeprefix(name)
    return key.startswith(name) and (not line or (line[0] == "@" and line[1:].isdigit()))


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
    """Whether ``row`` has covered/total lines, branches as a pair if at all, and
    a whole number for its start line where it gives one."""
    if not isinstance(row, dict) or not _pair(row.get("lines")):
        return False
    if "line" in row and type(row["line"]) is not int:
        return False
    return "branches" not in row or _pair(row["branches"])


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
        return Report(commit, behind, error="the note lacks covered/total line counts")
    if not note["files"]:
        # Not "the tests loaded nothing": a run that measured no file measured nothing.
        return Report(commit, behind, error="the note reports no file")
    tool = str(note.get("tool") or "")[:TOOL_SHOWN]
    said = note.get("tests")
    tests = " ".join(said.split())[:TESTS_SHOWN] if isinstance(said, str) else ""
    return Report(commit, behind, tool, note["files"], tests=tests)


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


PublishedState = Literal["published", "missing", "invalid"]


@dataclass(frozen=True)
class Published:
    """Whether a repo's CI publishes test coverage, as of one commit.

    ``missing``: this copy of the repo holds no note on the last ``LOOKBACK``
    mainline commits. A repo that never opted in looks like that, and so
    does one whose notes were never fetched here: a plain clone or fetch
    skips them, and only a hub-managed clone asks for them. No totals are kept: a
    repo-wide figure would be a number to aim at, and a refactor needs the
    figures of the code it touches.
    """

    state: PublishedState
    commit: str = ""  # the newest commit the tests ran on
    behind: int = 0  # mainline commits from it to the one asked about
    tool: str = ""
    tests: str = ""
    files: int = 0
    error: str = ""


def published(entry: RepoEntry, at: str) -> Published:
    """What the repo publishes, by the newest note at or before ``at``.

    A repo that cannot be read gives ``invalid`` with git's reason, never an
    exception.
    """
    try:
        report = newest(entry, at)
    except RepoAccessError as exc:
        return Published("invalid", error=str(exc))
    if report is None:
        return Published("missing")
    if report.error:
        return Published("invalid", report.commit, report.behind, error=report.error)
    return Published(
        "published", report.commit, report.behind, report.tool, report.tests, len(report.files)
    )


def _unchanged(entry: RepoEntry, path: str, then: str, now: str) -> bool:
    in_repo = f"{entry.subdir.strip('/')}/{path}" if entry.subdir else path
    before = gitio.tree_blobs(entry.path, then, in_repo)
    return bool(before) and before == gitio.tree_blobs(entry.path, now, in_repo)


def _for_path(entry: RepoEntry, report: Report | None, measured: str, path: str) -> FileCoverage:
    if report is None:
        return FileCoverage("missing")
    known = FileCoverage("measured", report.commit, report.behind, report.tool, tests=report.tests)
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
