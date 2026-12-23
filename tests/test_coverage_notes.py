"""Test coverage read from git notes: quoted only for a file as the tests ran it.

The notes are written with plain git here, or by the kit's own script where
the test is that the hub reads what the kit publishes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import clone_of, commit_files, git, make_measurable_repo

from guardrail_hub import checkouts, coverage_notes, gitio
from guardrail_hub.config import CheckoutsConfig, HubConfig, ServerConfig
from guardrail_hub.kit import kit_root
from guardrail_hub.mcp_answers import (
    file_tested,
    function_shape,
    function_tested,
    module_files,
    published_payload,
)
from guardrail_hub.models import RepoEntry
from guardrail_hub.store import RepoStore

CORE = "src/mini/core.py"
API = "src/mini/api.py"
COUNTS: dict[str, Any] = {
    "lines": [1, 2],
    "branches": [0, 0],
    "functions": {"double": {"line": 1, "lines": [1, 1], "branches": [0, 0]}},
}


def _note(files: dict[str, Any] | None = None, **more: Any) -> str:
    evidence = {"format": 1, "tool": "coverage.py 7.18.0", "files": files or {CORE: COUNTS}}
    return json.dumps({**evidence, **more})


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
    assert (found.tool, found.tests) == ("coverage.py 7.18.0", "")
    assert found.counts["lines"] == [1, 2]
    assert found.function("double", 1, False) == {"line": 1, "lines": [1, 1], "branches": [0, 0]}
    assert found.function("absent", 9, False) is None


@pytest.mark.parametrize(
    ("said", "read"),
    [
        ("pytest -m 'not integration'", "pytest -m 'not integration'"),
        # The label is the repo's text: one line of it, and no more than a label.
        ("unit\n tests", "unit tests"),
        ("x" * 500, "x" * coverage_notes.TESTS_SHOWN),
        (["unit"], ""),
    ],
)
def test_a_note_says_which_tests_ran_in_the_repo_s_own_words(
    repo: Path, said: object, read: str
) -> None:
    _attach(repo, _head(repo), _note(tests=said))

    found = _coverage(repo)

    assert (found.state, found.tests) == ("measured", read)
    shown = file_tested({CORE: found}, CORE)
    assert shown is not None and shown["tests"] == (read or None)


def test_a_repo_that_publishes_nothing_is_missing_not_untested(repo: Path) -> None:
    found = _coverage(repo)

    assert (found.state, found.commit, dict(found.counts)) == ("missing", "", {})


def test_an_older_note_still_speaks_for_a_file_unchanged_since(repo: Path) -> None:
    tested = _head(repo)
    _attach(repo, tested, _note())
    commit_files(repo, {API: "def handle(x: int) -> int:\n    return x\n"}, "change the api")

    found = _coverage(repo)

    assert (found.state, found.commit, found.behind) == ("measured", tested, 1)
    assert found.function("double", 1, False) is not None


def test_a_file_changed_since_the_tests_ran_is_stale_and_carries_no_figures(repo: Path) -> None:
    tested = _head(repo)
    _attach(repo, tested, _note({CORE: COUNTS, API: COUNTS}))
    commit_files(repo, {CORE: "def double(x: int) -> int:\n    return x + x\n"}, "rewrite")

    found = _coverage(repo)

    assert (found.state, found.commit, found.behind) == ("stale", tested, 1)
    assert dict(found.counts) == {} and found.function("double", 1, False) is None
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
        (_note({CORE: {}}), "covered/total"),
        (_note({CORE: {"branches": [1, 2]}}), "covered/total"),
        (_note({CORE: {"lines": [1, 2], "functions": {"f": {}}}}), "covered/total"),
        (_note({CORE: {"lines": [1, 2], "functions": {"f": {"lines": [1, 1], "line": "4"}}}}), "c"),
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
    assert found.state == "measured" and found.function("double", 1, False) is not None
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
    tip = {
        "functions": {"mini.core.Parser.parse": {"module": "mini.core", "path": CORE, "line": 9}}
    }

    found = {CORE: _coverage(repo)}

    assert function_tested(tip, "mini.core.Parser.parse", found) == {
        "lines": {"covered": 0, "total": 3},
        "branches": {"covered": 0, "total": 2},
    }
    assert function_tested(tip, "mini.core", found) is None
    assert function_tested(tip, "mini.core.Parser.parse", None) is None


def test_a_cpp_function_is_counted_in_the_file_of_its_module_it_is_written_in(
    repo: Path,
) -> None:
    header, size = "src/mini/core.h", "mini::Parser::size() const"
    inline = {"lines": [1, 1], "functions": {size: {"line": 4, "lines": [1, 1]}}}
    _attach(repo, _head(repo), _note({CORE: COUNTS, header: inline}))
    row = {"module": "mini.core", "path": CORE, "paths": [CORE, header]}
    tip = {
        "functions": {
            f"mini.core.{size}": {**row, "file": header, "line": 4},
            "mini.core.mini::Parser::lost()": {**row, "file": "src/mini/lost.h", "line": 2},
        }
    }

    files = module_files(tip, "mini.core", CORE)
    covers = coverage_notes.for_files(_entry(repo), _head(repo), files)
    module = file_tested(covers, CORE)

    assert files == [CORE, header]
    assert function_tested(tip, f"mini.core.{size}", covers) == {
        "lines": {"covered": 1, "total": 1}
    }
    assert function_tested(tip, "mini.core.mini::Parser::lost()", covers) is None
    # Its line is a line of the header: the answer says so, or the reader opens the wrong file.
    assert function_shape(tip, f"mini.core.{size}") == {"file": header, "line": 4}
    assert module is not None and module["state"] == "measured"
    assert module["other_files"] == [
        {
            "path": header,
            "state": "measured",
            "file": {"lines": {"covered": 1, "total": 1}},
            "note": "",
        }
    ]
    assert module_files({"functions": {}}, "mini.core", CORE) == [CORE]
    one_file = file_tested({CORE: covers[CORE]}, CORE)
    assert one_file is not None and "other_files" not in one_file


@pytest.mark.parametrize("mark", ["#", "@"])
def test_a_cpp_signature_holding_a_mark_of_its_own_keeps_its_figures(repo: Path, mark: str) -> None:
    # The kit numbers a second definition ``name#2`` and a report keys one
    # ``name@<line>``: a default argument can hold either character.
    header = "src/mini/core.h"
    strip = f"mini::Parser::strip(char comment = '{mark}')"
    counts = {"line": 7, "lines": [3, 23], "branches": [2, 42]}
    again = {"line": 40, "lines": [1, 2], "branches": [0, 0]}
    functions = {strip: counts, f"{strip}@40": again}
    _attach(repo, _head(repo), _note({header: {"lines": [4, 25], "functions": functions}}))
    row = {"module": "mini.core", "path": CORE, "paths": [CORE, header], "file": header}
    tip = {
        "functions": {
            f"mini.core.{strip}": {**row, "line": 7},
            f"mini.core.{strip}#2": {**row, "line": 40},
        }
    }
    covers = coverage_notes.for_files(_entry(repo), _head(repo), [CORE, header])

    assert function_tested(tip, f"mini.core.{strip}", covers) == {
        "lines": {"covered": 3, "total": 23},
        "branches": {"covered": 2, "total": 42},
    }
    second = function_tested(tip, f"mini.core.{strip}#2", covers)
    assert second is not None and second["lines"] == {"covered": 1, "total": 2}


def test_figures_from_an_older_commit_say_how_old_and_stale_ones_are_withheld(repo: Path) -> None:
    tested = _head(repo)
    _attach(repo, tested, _note({CORE: COUNTS, API: COUNTS}))
    commit_files(repo, {CORE: "def double(x: int) -> int:\n    return x + x\n"}, "rewrite")

    older = file_tested({API: _coverage(repo, API)}, API)
    stale = file_tested({CORE: _coverage(repo)}, CORE)

    assert older is not None and stale is not None
    assert (older["state"], older["commits_behind"]) == ("measured", 1)
    assert f"measured at {tested[:12]}, 1 mainline commits before" in older["note"]
    assert (stale["state"], stale["file"], stale["commit"]) == ("stale", None, tested)
    assert (
        function_tested(
            {"functions": {"mini.core.double": {"module": "mini.core", "path": CORE}}},
            "mini.core.double",
            {CORE: _coverage(repo)},
        )
        is None
    )


# How coverage.py reports a module with two overload stubs, their implementation,
# a property and its setter: per definition from 7.18, one entry per name with the
# last definition's line from 7.13.1, and no line at all before that.
_RUN, _NOT_RUN = {"lines": [2, 3]}, {"lines": [0, 0]}
REPEATED = {
    "7.18": {
        "pick@5": {"line": 5, **_NOT_RUN},
        "pick@7": {"line": 7, **_NOT_RUN},
        "pick": {"line": 8, **_RUN},
        "Box.v": {"line": 19, "lines": [0, 1]},
        "Box.v@23": {"line": 23, "lines": [2, 2]},
    },
    "7.13": {"pick": {"line": 8, **_RUN}, "Box.v": {"line": 23, "lines": [2, 2]}},
    "7.6": {"pick": _RUN, "Box.v": {"lines": [2, 2]}, "once": {"lines": [1, 1]}},
}
TIP = {
    "functions": {
        "mini.core.pick": {"module": "mini.core", "path": CORE, "line": 5},
        "mini.core.pick#2": {"module": "mini.core", "path": CORE, "line": 7},
        "mini.core.pick#3": {"module": "mini.core", "path": CORE, "line": 8},
        "mini.core.Box.v": {"module": "mini.core", "path": CORE, "line": 19},
        "mini.core.Box.v#2": {"module": "mini.core", "path": CORE, "line": 23},
        "mini.core.once": {"module": "mini.core", "path": CORE, "line": 30},
    }
}


def _tested(repo: Path, version: str) -> dict[str, Any]:
    _attach(repo, _head(repo), _note({CORE: {"lines": [5, 8], "functions": REPEATED[version]}}))
    found = {CORE: _coverage(repo)}
    return {
        target.removeprefix("mini.core."): function_tested(TIP, target, found)
        for target in TIP["functions"]
    }


def test_a_name_defined_twice_gets_the_figures_of_the_definition_on_its_own_line(
    repo: Path,
) -> None:
    tested = _tested(repo, "7.18")

    # The implementation's figures go to the implementation, not to the first stub.
    assert tested["pick#3"] == {"lines": {"covered": 2, "total": 3}}
    assert tested["pick"] == {"lines": {"covered": 0, "total": 0}}
    assert tested["Box.v"] == {"lines": {"covered": 0, "total": 1}}
    assert tested["Box.v#2"] == {"lines": {"covered": 2, "total": 2}}


def test_a_report_that_merges_repeated_definitions_vouches_only_for_the_line_it_names(
    repo: Path,
) -> None:
    tested = _tested(repo, "7.13")

    assert tested["pick#3"] == {"lines": {"covered": 2, "total": 3}}
    assert tested["Box.v#2"] == {"lines": {"covered": 2, "total": 2}}
    assert tested["pick"] is None and tested["pick#2"] is None and tested["Box.v"] is None


def test_without_start_lines_only_a_name_defined_once_has_figures(repo: Path) -> None:
    tested = _tested(repo, "7.6")

    assert tested["once"] == {"lines": {"covered": 1, "total": 1}}
    assert {tested[name] for name in ("pick", "pick#2", "pick#3", "Box.v", "Box.v#2")} == {None}


def test_the_matching_follows_what_coverage_py_itself_writes(tmp_path: Path) -> None:
    """Runs coverage.py, so a change in how it names repeated definitions fails here."""
    sys.path.insert(0, str(kit_root() / "scripts"))
    import coverage_evidence  # pyright: ignore[reportMissingImports]

    module = tmp_path / "src" / "mini" / "core.py"
    module.parent.mkdir(parents=True)
    module.write_text(
        "from typing import overload\n\n\n"
        "@overload\ndef pick(x: int) -> int: ...\n"
        "@overload\ndef pick(x: str) -> str: ...\n"
        "def pick(x):\n    if x:\n        return x\n    return x\n\n\n"
        "class Box:\n    @property\n    def v(self) -> int:\n        return 0\n\n"
        "    @v.setter\n    def v(self, value: int) -> None:\n        self._v = value\n",
        encoding="utf-8",
    )
    (tmp_path / "run.py").write_text(
        "import sys\nsys.path.insert(0, 'src')\nfrom mini import core\n"
        "core.pick(1)\ncore.Box().v = 3\n",
        encoding="utf-8",
    )
    coverage = [sys.executable, "-m", "coverage"]
    data = ["--data-file", str(tmp_path / ".coverage")]
    subprocess.run([*coverage, "run", *data, "run.py"], cwd=tmp_path, check=True)
    subprocess.run([*coverage, "json", *data, "-q", "-o", "report.json"], cwd=tmp_path, check=True)
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    evidence = coverage_evidence.normalize(report, tmp_path, tmp_path / "src" / "mini", tmp_path)
    found = coverage_notes.FileCoverage("measured", counts=evidence["files"][CORE])

    implementation = found.function("pick", 8, True)
    setter = found.function("Box.v", 20, True)

    assert implementation is not None and implementation["lines"] == [2, 3]
    assert setter is not None and setter["lines"] == [1, 1]
    assert found.function("pick", 5, True) == {"line": 5, "lines": [0, 0]}
    assert found.function("Box.v", 16, True) == {"line": 16, "lines": [0, 1]}


def test_a_notes_ref_the_origin_withdrew_stops_being_read(tmp_path: Path) -> None:
    origin = make_measurable_repo(tmp_path / "origin")[0]
    _attach(origin, _head(origin), _note())
    work = clone_of(origin, tmp_path / "work")
    cfg = CheckoutsConfig(enabled=True, dir=tmp_path / "data")
    managed = checkouts.resolve(cfg, _entry(work))

    assert checkouts.refresh(cfg, _entry(work)) == ""
    published = coverage_notes.for_files(managed, _head(origin), [CORE])[CORE].state
    git(origin, "update-ref", "-d", coverage_notes.notes_ref(""))
    assert checkouts.refresh(cfg, _entry(work)) == ""

    assert published == "measured"
    assert coverage_notes.for_files(managed, _head(origin), [CORE])[CORE].state == "missing"


# ── Whether a repo publishes at all ────────────────────────────────────


def test_a_repo_whose_ci_publishes_says_where_the_newest_run_was(repo: Path) -> None:
    ran_on = _head(repo)
    _attach(repo, ran_on, _note({CORE: COUNTS, API: COUNTS}, tests="pytest tests/unit"))
    commit_files(repo, {API: "X = 1\n"}, "a commit CI has not reported on yet")

    found = coverage_notes.published(_entry(repo), _head(repo))

    assert (found.state, found.commit, found.behind) == ("published", ran_on, 1)
    assert (found.tool, found.tests, found.files) == ("coverage.py 7.18.0", "pytest tests/unit", 2)
    assert published_payload(found, managed=False) == {
        "state": "published",
        "commit": ran_on,
        "commits_behind": 1,
        "tool": "coverage.py 7.18.0",
        "tests": "pytest tests/unit",
        "files": 2,
        "note": "",
    }


def test_a_repo_that_never_opted_in_publishes_nothing(repo: Path) -> None:
    found = coverage_notes.published(_entry(repo), _head(repo))

    shown = published_payload(found, managed=False)
    assert found == coverage_notes.Published("missing")
    assert (shown["state"], shown["commit"], shown["files"]) == ("missing", None, None)
    # Not finding a note is not proof that none is published: say what was searched.
    assert shown["note"].startswith(
        "no coverage note in the hub's copy of the repo, on the last 200"
    )
    assert "a plain fetch skips them, so fetch refs/notes/guardrail/*" in shown["note"]
    assert "refresh it" in published_payload(found, managed=True)["note"]


def test_notes_the_working_copy_never_fetched_are_found_once_it_does(tmp_path: Path) -> None:
    origin = make_measurable_repo(tmp_path / "origin")[0]
    _attach(origin, _head(origin), _note())
    work = clone_of(origin, tmp_path / "work")  # a plain clone brings no notes

    before = coverage_notes.published(_entry(work), _head(origin))
    git(work, "fetch", "-q", "origin", "refs/notes/guardrail/*:refs/notes/guardrail/*")

    assert before.state == "missing"
    assert coverage_notes.published(_entry(work), _head(origin)).state == "published"


def test_a_note_that_reports_no_file_is_not_a_repo_that_publishes(repo: Path) -> None:
    _attach(repo, _head(repo), json.dumps({"format": 1, "tool": "another tool", "files": {}}))

    found = coverage_notes.published(_entry(repo), _head(repo))
    file = _coverage(repo)

    # Both answers read the one note the same way: not "the tests never loaded this file".
    assert (found.state, found.error) == ("invalid", "the note reports no file")
    assert (file.state, file.error, dict(file.counts)) == (
        "invalid",
        "the note reports no file",
        {},
    )


def test_the_store_answers_for_the_commit_the_caller_s_findings_describe(repo: Path) -> None:
    first = _head(repo)
    _attach(repo, first, _note(tests="the first run"))
    commit_files(repo, {API: "X = 1\n"}, "a newer commit, with a note of its own")
    _attach(repo, _head(repo), _note(tests="the second run"))
    store = RepoStore(HubConfig(repos=(_entry(repo),), server=ServerConfig()))

    at_first = store.tests_published(_entry(repo), first)
    at_tip = store.tests_published(_entry(repo), "")  # nothing measured: the tip

    assert (at_first.commit, at_first.behind, at_first.tests) == (first, 0, "the first run")
    assert (at_tip.commit, at_tip.tests) == (_head(repo), "the second run")


def test_a_note_that_is_not_evidence_is_invalid_and_says_why(repo: Path) -> None:
    _attach(repo, _head(repo), "not json")

    found = coverage_notes.published(_entry(repo), _head(repo))

    assert (found.state, found.commit, found.error) == (
        "invalid",
        _head(repo),
        "the note is not JSON",
    )
    assert published_payload(found, managed=False)["note"] == "the note is not JSON"


def test_a_repo_that_cannot_be_read_is_invalid_not_an_exception(tmp_path: Path) -> None:
    found = coverage_notes.published(_entry(tmp_path / "nowhere"), "HEAD")

    assert found.state == "invalid" and found.error
