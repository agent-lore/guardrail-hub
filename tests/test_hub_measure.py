"""Hub-side measurement: the canonical analyzer over exported commits, cached.

The end-to-end cases run the real analyzer (a child process per commit) over
the tiny project from ``make_measurable_repo``; the backfill-ordering cases
replace the analyzer so they exercise only the walk.
"""

from __future__ import annotations

import gzip
import threading
from pathlib import Path

import pytest
from tests.conftest import (
    MINI_POLICY,
    commit_files,
    git,
    make_measurable_repo,
    mini_architecture,
)

from guardrail_hub import measure
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.kit import kit_version
from guardrail_hub.models import Measurement, RepoEntry


def _entry(repo: Path, subdir: str = "") -> RepoEntry:
    return RepoEntry(name="mini", path=repo, family="test", subdir=subdir)


def _no_analyzer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the analyzer with an instant success; returns the measured shas."""
    seen: list[str] = []

    def fake(entry: RepoEntry, sha: str, config_from: str, should_stop: object) -> Measurement:
        seen.append(sha)
        return Measurement(sha=sha, status="measured", metrics={"schema": 1})

    monkeypatch.setattr(measure, "_analyze", fake)
    return seen


def test_measures_a_commit_from_the_object_database_and_caches_it(tmp_path: Path) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    cache = tmp_path / "cache"
    # an uncommitted module must not be measured, and nothing may be written back
    (repo / "src" / "mini" / "scratch.py").write_text("X = 1\n", encoding="utf-8")
    status_before = git(repo, "status", "--porcelain")

    result = measure.measure(cache, _entry(repo), grown)

    assert result.status == "measured", result.error
    assert result.metrics["size"]["total_modules"] == 4  # __init__, core, api, store
    assert result.metrics["measurement"]["analyzer_version"] == kit_version()
    assert git(repo, "status", "--porcelain") == status_before
    path = measure.cache_file(cache, _entry(repo), grown)
    assert path.is_file() and path.parent.name == kit_version()
    assert measure.load(cache, _entry(repo), grown) == result


def test_commit_before_adoption_fails_fast_and_can_borrow_a_later_config(
    tmp_path: Path,
) -> None:
    repo, (pre_kit, adopted, _) = make_measurable_repo(tmp_path)
    cache = tmp_path / "cache"

    plain = measure.measure(cache, _entry(repo), pre_kit)

    assert (plain.status, plain.error) == ("failed", measure.NOT_ADOPTED)
    assert measure.load(cache, _entry(repo), pre_kit) == plain  # failures are cached too

    borrowed = measure.measure(cache, _entry(repo), pre_kit, config_from=adopted)

    assert borrowed.status == "measured", borrowed.error
    assert borrowed.borrowed_config == adopted
    assert borrowed.metrics["size"]["total_modules"] == 3


def test_broken_source_is_a_cached_failure_not_an_exception(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {"src/mini/core.py": "def broken(:\n"}, "break the parser")
    sha = git(repo, "rev-parse", "HEAD").strip()

    result = measure.measure(tmp_path / "cache", _entry(repo), sha)

    assert result.status == "failed"
    assert result.error.startswith("measure: cannot measure")
    assert measure.load(tmp_path / "cache", _entry(repo), sha) == result


def test_monorepo_subdir_is_measured_relative_to_its_own_root(tmp_path: Path) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path, subdir="server")

    result = measure.measure(tmp_path / "cache", _entry(repo, subdir="server"), grown)

    assert result.status == "measured", result.error
    assert result.metrics["modules"]["mini.core"]["path"] == "src/mini/core.py"


def test_dotted_root_package_is_refused_without_running_the_analyzer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    toml = '[project]\nroot_package = "mini.core"\n'
    commit_files(repo, {"docs/architecture.toml": toml}, "dotted")
    seen = _no_analyzer(monkeypatch)

    result = measure.measure(
        tmp_path / "cache", _entry(repo), git(repo, "rev-parse", "HEAD").strip()
    )

    assert result.status == "failed" and "dotted root_package" in result.error
    assert seen == []  # locating a dotted package would import the repo's code


def test_unreadable_cache_entry_counts_as_not_measured(tmp_path: Path) -> None:
    entry = _entry(tmp_path)
    path = measure.cache_file(tmp_path / "cache", entry, "a" * 40)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not gzip")

    assert measure.load(tmp_path / "cache", entry, "a" * 40) is None


def test_cache_directory_name_survives_an_unsafe_repo_name(tmp_path: Path) -> None:
    entry = RepoEntry(name="../evil name", path=tmp_path, family="test")

    path = measure.cache_file(tmp_path / "cache", entry, "a" * 40)

    assert path.is_relative_to(tmp_path / "cache")
    assert ".." not in path.relative_to(tmp_path / "cache").parts


def test_backfill_walks_newest_first_and_skips_what_is_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (pre_kit, adopted, grown) = make_measurable_repo(tmp_path)
    cache = tmp_path / "cache"
    seen = _no_analyzer(monkeypatch)
    outcomes: list[Measurement] = []

    first = measure.backfill(cache, _entry(repo), "main", limit=10, on_result=outcomes.append)

    assert first == 3
    assert [m.sha for m in outcomes] == [grown, adopted, pre_kit]
    assert seen == [grown, adopted]  # the pre-kit commit never reaches the analyzer
    assert measure.backfill(cache, _entry(repo), "main", limit=10) == 0  # all cached now


def test_backfill_limit_stop_force_and_pre_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (pre_kit, _, grown) = make_measurable_repo(tmp_path)
    cache, entry = tmp_path / "cache", _entry(repo)
    seen = _no_analyzer(monkeypatch)

    assert measure.backfill(cache, entry, "main", limit=1) == 1
    assert seen == [grown]  # the limit keeps the newest commits

    assert measure.backfill(cache, entry, "main", limit=10, should_stop=lambda: True) == 0
    # stopping takes effect between commits: one more is measured, then the walk ends
    assert measure.backfill(cache, entry, "main", limit=10, should_stop=lambda: len(seen) > 1) == 1

    assert measure.backfill(cache, entry, "main", limit=10) == 1
    seen.clear()
    assert measure.backfill(cache, entry, "main", limit=10, pre_adoption=True) == 1
    assert seen == [pre_kit]  # only the not-adopted commit is retried
    assert measure.load(cache, entry, pre_kit) == Measurement(
        sha=pre_kit, status="measured", metrics={"schema": 1}
    )

    seen.clear()
    assert measure.backfill(cache, entry, "main", limit=10, force=True) == 3


def test_cache_entry_with_a_damaged_body_counts_as_not_measured(tmp_path: Path) -> None:
    entry = _entry(tmp_path)
    path = measure.cache_file(tmp_path / "cache", entry, "b" * 40)
    path.parent.mkdir(parents=True)
    # a valid gzip header over a ruined body fails inside zlib, not as an OSError
    path.write_bytes(gzip.compress(b"x")[:10] + b"\xff" * 100)

    assert measure.load(tmp_path / "cache", entry, "b" * 40) is None


def test_concurrent_measurements_of_one_commit_each_publish_a_whole_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    cache, entry = tmp_path / "cache", _entry(repo)
    _no_analyzer(monkeypatch)
    start = threading.Barrier(8)
    results: list[Measurement] = []

    def worker() -> None:
        start.wait(timeout=10)
        results.append(measure.measure(cache, entry, grown))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 8 and {r.status for r in results} == {"measured"}
    assert measure.load(cache, entry, grown) == results[0]
    leftovers = [p.name for p in measure.cache_file(cache, entry, grown).parent.iterdir()]
    assert leftovers == [f"{grown}.json.gz"]  # no partial files left behind


def _fake_kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Point the hub at a kit whose analyzer is ``script`` (to stage its failures)."""
    kit = tmp_path / "kit"
    (kit / "scripts").mkdir(parents=True)
    (kit / "scripts" / "measure.py").write_text(script, encoding="utf-8")
    monkeypatch.setattr(measure, "kit_root", lambda: kit)


def test_analyzer_crash_is_reported_but_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    cache, entry = tmp_path / "cache", _entry(repo)
    _fake_kit(tmp_path, monkeypatch, "import sys\nprint('killed', file=sys.stderr)\nsys.exit(3)\n")

    result = measure.measure(cache, entry, grown)

    # exit 2 is the analyzer's verdict on the tree; anything else is the environment
    assert (result.status, result.error) == ("failed", "killed")
    assert measure.load(cache, entry, grown) is None  # so the next pass tries again


def test_git_failure_is_reported_but_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    cache, entry = tmp_path / "cache", _entry(repo)

    def no_export(*args: object, **kwargs: object) -> None:
        raise RepoAccessError("git archive timed out")

    monkeypatch.setattr(measure.gitio, "export_tree", no_export)

    result = measure.measure(cache, entry, grown)

    assert (result.status, result.error) == ("failed", "git archive timed out")
    assert measure.load(cache, entry, grown) is None


def test_stopping_kills_a_running_analysis_and_caches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    cache, entry = tmp_path / "cache", _entry(repo)
    _fake_kit(tmp_path, monkeypatch, "import time\ntime.sleep(600)\n")

    result = measure.measure(cache, entry, grown, should_stop=lambda: True)

    assert result.status == "failed" and "stopped" in result.error
    assert measure.load(cache, entry, grown) is None


def test_analyzer_timeout_is_not_a_verdict_so_the_next_pass_tries_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    cache, entry = tmp_path / "cache", _entry(repo)
    _fake_kit(tmp_path, monkeypatch, "import time\ntime.sleep(600)\n")
    monkeypatch.setattr(measure, "ANALYZER_TIMEOUT_S", 0)
    monkeypatch.setattr(measure, "_POLL_S", 0.05)
    outcomes: list[Measurement] = []

    stopped = measure.measure(cache, entry, grown, should_stop=lambda: True)
    untouched = measure.pending(cache, entry, grown, 1)
    first = measure.backfill(cache, entry, grown, limit=1, on_result=outcomes.append)
    second = measure.backfill(cache, entry, grown, limit=1, on_result=outcomes.append)

    # a slow machine must not leave a permanent gap: nothing cached, tried again
    assert (first, second) == (1, 1)
    assert [o.error for o in outcomes] == ["analyzer timed out"] * 2
    assert measure.load(cache, entry, grown) is None
    # An abandoned analysis is no attempt: the commit is still to come. One
    # that ran and timed out is not, or the count would never reach 0.
    assert (stopped.error, untouched) == ("stopped before the analyzer finished", 1)
    assert measure.pending(cache, entry, grown, 1) == 0


def test_borrowed_config_measures_the_code_but_claims_no_policy_or_outcomes(
    tmp_path: Path,
) -> None:
    repo, (pre_kit, _, _) = make_measurable_repo(tmp_path)
    cache, entry = tmp_path / "cache", _entry(repo)
    commit_files(
        repo, {"docs/architecture.toml": mini_architecture(with_store=True) + MINI_POLICY}, "policy"
    )
    tip = git(repo, "rev-parse", "HEAD").strip()

    own = measure.measure(cache, entry, tip)
    borrowed = measure.measure(cache, entry, pre_kit, config_from=tip)

    assert own.metrics["review"]["enforce_new_edges"] is True
    assert len(own.metrics["quality"]["outcomes"]) == 1
    assert borrowed.status == "measured", borrowed.error
    assert borrowed.metrics["size"]["total_modules"] == 3  # the code is still measured
    # the policy and the outcome were decided at `tip`, not at this commit
    assert "review" not in borrowed.metrics
    assert borrowed.metrics["quality"]["outcomes"] == []
    assert measure.load(cache, entry, pre_kit) == borrowed


def test_borrowed_config_naming_a_layout_the_commit_lacks_is_a_gap_not_zero_modules(
    tmp_path: Path,
) -> None:
    repo, (pre_kit, _, _) = make_measurable_repo(tmp_path)
    moved = mini_architecture().replace('src_layout = "src"', 'src_layout = "lib"')
    commit_files(repo, {"docs/architecture.toml": moved, "lib/mini/__init__.py": ""}, "move")
    tip = git(repo, "rev-parse", "HEAD").strip()

    result = measure.measure(tmp_path / "cache", _entry(repo), pre_kit, config_from=tip)

    assert result.status == "failed"
    assert "source root lib/mini/ is not in the measured tree" in result.error


def test_src_layout_outside_the_project_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    toml = '[project]\nroot_package = "mini"\nsrc_layout = "../elsewhere"\n'
    commit_files(repo, {"docs/architecture.toml": toml}, "escape")
    seen = _no_analyzer(monkeypatch)

    result = measure.measure(
        tmp_path / "cache", _entry(repo), git(repo, "rev-parse", "HEAD").strip()
    )

    assert result.status == "failed" and "inside the project" in result.error
    assert seen == []
