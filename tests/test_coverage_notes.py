"""Test coverage read from git notes: quoted only for a file as the tests ran it.

The notes are written with plain git here, or by the kit's own script where
the test is that the hub reads what the kit publishes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import clone_of, commit_files, git, make_measurable_repo

from guardrail_hub import checkouts, coverage_notes, gitio
from guardrail_hub.config import CheckoutsConfig
from guardrail_hub.kit import kit_root
from guardrail_hub.mcp_answers import file_tested, function_tested
from guardrail_hub.models import RepoEntry

CORE = "src/mini/core.py"
API = "src/mini/api.py"
COUNTS: dict[str, Any] = {
    "lines": [1, 2],
    "branches": [0, 0],
    "functions": {"double": {"line": 1, "lines": [1, 1], "branches": [0, 0]}},
}


def _note(files: dict[str, Any] | None = None) -> str:
    evidence = {"format": 1, "tool": "coverage.py 7.18.0", "files": files or {CORE: COUNTS}}
    return json.dumps(evidence)


def _attach(repo: Path, commit: str, text: str, ref: str = "") -> None:
    note = repo / ".git" / "note.json"
    note.write_text(text, encoding="utf-8")
    ref = ref or coverage_notes.notes_ref("")
    git(repo, "notes", "--ref", ref, "add", "--force", "--file", str(note), commit)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_measurable_repo(tmp_path)[0]


def _entry(repo: Path, subdir: str = "") -> RepoEntry:
    return RepoEntry(name="mini", path=repo, family="test", subdir=subdir)


def _head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def _coverage(repo: Path, path: str = CORE, subdir: str = "") -> coverage_notes.FileCoverage:
    return coverage_notes.for_files(_entry(repo, subdir), _head(repo), [path])[path]


def test_a_note_on_the_measured_commit_gives_the_file_and_its_functions(repo: Path) -> None:
    _attach(repo, _head(repo), _note())

    found = _coverage(repo)

    assert (found.state, found.commit, found.behind) == ("measured", _head(repo), 0)
    assert found.tool == "coverage.py 7.18.0"
    assert found.counts["lines"] == [1, 2]
    assert found.function("double") == {"line": 1, "lines": [1, 1], "branches": [0, 0]}
    assert found.function("absent") is None


def test_a_repo_that_publishes_nothing_is_missing_not_untested(repo: Path) -> None:
    found = _coverage(repo)

    assert (found.state, found.commit, dict(found.counts)) == ("missing", "", {})


def test_an_older_note_still_speaks_for_a_file_unchanged_since(repo: Path) -> None:
    tested = _head(repo)
    _attach(repo, tested, _note())
    commit_files(repo, {API: "def handle(x: int) -> int:\n    return x\n"}, "change the api")

    found = _coverage(repo)

    assert (found.state, found.commit, found.behind) == ("measured", tested, 1)
    assert found.function("double") is not None


def test_a_file_changed_since_the_tests_ran_is_stale_and_carries_no_figures(repo: Path) -> None:
    tested = _head(repo)
    _attach(repo, tested, _note({CORE: COUNTS, API: COUNTS}))
    commit_files(repo, {CORE: "def double(x: int) -> int:\n    return x + x\n"}, "rewrite")

    found = _coverage(repo)

    assert (found.state, found.commit, found.behind) == ("stale", tested, 1)
    assert dict(found.counts) == {} and found.function("double") is None
    assert _coverage(repo, API).state == "measured"


def test_a_file_the_test_run_did_not_report_is_unreported(repo: Path) -> None:
    _attach(repo, _head(repo), _note())

    assert _coverage(repo, API).state == "unreported"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("not json", "not JSON"),
        ("[" * 100_000, "not JSON"),
        (json.dumps({"format": 2, "files": {}}), "format 1"),
        (_note({CORE: {"lines": [3, 2]}}), "covered/total"),
        (_note({CORE: {"lines": [1, 2], "functions": {"f": {"lines": ["1", 2]}}}}), "covered"),
        (_note({CORE: "all of it"}), "covered/total"),
    ],
)
def test_a_note_that_is_not_evidence_is_invalid_with_the_reason(
    repo: Path, text: str, reason: str
) -> None:
    _attach(repo, _head(repo), text)

    found = _coverage(repo)

    assert found.state == "invalid" and reason in found.error
    assert dict(found.counts) == {}


def test_a_note_too_large_to_be_evidence_is_never_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _attach(repo, _head(repo), _note())
    monkeypatch.setattr(coverage_notes, "MAX_BYTES", 10)
    monkeypatch.setattr(gitio, "blob_bytes", lambda *_: pytest.fail("read an oversized note"))

    assert "over 10 bytes" in _coverage(repo).error


def test_a_repo_git_cannot_read_is_invalid_never_an_exception(tmp_path: Path) -> None:
    found = coverage_notes.for_files(_entry(tmp_path / "absent"), "0" * 40, [CORE])[CORE]

    assert found.state == "invalid" and found.error


def test_each_instance_of_a_monorepo_reads_its_own_notes(tmp_path: Path) -> None:
    repo = make_measurable_repo(tmp_path, subdir="server")[0]
    _attach(repo, _head(repo), _note(), coverage_notes.notes_ref("server"))

    assert _coverage(repo, subdir="server").state == "measured"
    assert _coverage(repo).state == "missing"
    commit_files(repo, {"server/" + CORE: "def double(x: int) -> int:\n    return 0\n"})
    assert _coverage(repo, subdir="server").state == "stale"


def test_the_hub_reads_what_the_kit_publishes(tmp_path: Path) -> None:
    sys.path.insert(0, str(kit_root() / "scripts"))
    import coverage_evidence  # pyright: ignore[reportMissingImports]

    origin = make_measurable_repo(tmp_path / "origin")[0]
    job = clone_of(origin, tmp_path / "job")
    evidence = tmp_path / "evidence.json"
    evidence.write_text(_note(), encoding="utf-8")
    coverage_evidence.publish(job, evidence, "HEAD", "origin")
    cfg = CheckoutsConfig(enabled=True, dir=tmp_path / "data")
    entry = _entry(job)

    assert checkouts.refresh(cfg, entry) == ""

    managed = checkouts.resolve(cfg, entry)
    found = coverage_notes.for_files(managed, _head(origin), [CORE])[CORE]
    assert found.state == "measured" and found.function("double") is not None
    assert coverage_evidence.notes_ref(job) == coverage_notes.notes_ref("")
    (job / "server").mkdir()
    assert coverage_evidence.notes_ref(job / "server") == coverage_notes.notes_ref("server")


def test_refreshing_a_clone_whose_origin_publishes_no_notes_is_not_an_error(
    tmp_path: Path,
) -> None:
    origin = make_measurable_repo(tmp_path / "origin")[0]
    work = clone_of(origin, tmp_path / "work")
    cfg = CheckoutsConfig(enabled=True, dir=tmp_path / "data")

    assert checkouts.refresh(cfg, _entry(work)) == ""
    assert gitio.note_blobs(checkouts.resolve(cfg, _entry(work)).path, "refs/notes/x") == {}


def test_a_failed_notes_fetch_says_the_branch_itself_is_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = make_measurable_repo(tmp_path / "origin")[0]
    work = clone_of(origin, tmp_path / "work")
    cfg = CheckoutsConfig(enabled=True, dir=tmp_path / "data")

    def refuse(repo: Path, remote: str = "origin") -> None:
        raise gitio.RepoAccessError("the remote hung up")

    monkeypatch.setattr(gitio, "fetch_evidence", refuse)

    error = checkouts.refresh(cfg, _entry(work))

    assert "evidence notes were not fetched: the remote hung up" in error
    assert gitio.head_sha(checkouts.resolve(cfg, _entry(work)).path) == _head(origin)


def test_a_method_s_figures_are_found_by_its_name_within_the_module(repo: Path) -> None:
    counts = {"line": 9, "lines": [0, 3], "branches": [0, 2]}
    _attach(
        repo, _head(repo), _note({CORE: {"lines": [5, 8], "functions": {"Parser.parse": counts}}})
    )
    tip = {"functions": {"mini.core.Parser.parse": {"module": "mini.core", "line": 9}}}

    found = _coverage(repo)

    assert function_tested(tip, "mini.core.Parser.parse", found) == {
        "lines": {"covered": 0, "total": 3},
        "branches": {"covered": 0, "total": 2},
    }
    assert function_tested(tip, "mini.core", found) is None
    assert function_tested(tip, "mini.core.Parser.parse", None) is None


def test_figures_from_an_older_commit_say_how_old_and_stale_ones_are_withheld(repo: Path) -> None:
    tested = _head(repo)
    _attach(repo, tested, _note({CORE: COUNTS, API: COUNTS}))
    commit_files(repo, {CORE: "def double(x: int) -> int:\n    return x + x\n"}, "rewrite")

    older, stale = file_tested(_coverage(repo, API)), file_tested(_coverage(repo))

    assert older is not None and stale is not None
    assert (older["state"], older["commits_behind"]) == ("measured", 1)
    assert f"measured at {tested[:12]}, 1 mainline commits before" in older["note"]
    assert (stale["state"], stale["file"], stale["commit"]) == ("stale", None, tested)
    assert (
        function_tested(
            {"functions": {"mini.core.double": {"module": "mini.core"}}},
            "mini.core.double",
            _coverage(repo),
        )
        is None
    )
