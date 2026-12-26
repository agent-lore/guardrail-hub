"""The dashboard's views over hub-measured commits — no committed snapshot anywhere.

One module-scoped world: the tiny project from ``make_measurable_repo`` and a
``RepoStore`` with ``[measure]`` on. The world is measured once (the real
analyzer); tests that need a not-yet-measured state build their own store.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import (
    MINI_POLICY,
    away_during_one_call,
    commit_files,
    commit_snapshot,
    git,
    make_measurable_repo,
    make_metrics,
    mini_architecture,
)

from guardrail_hub import (
    archmap,
    budget_ledger,
    coupling,
    findings,
    gitio,
    history,
    hotspots,
    kit,
    measure,
    repo_scan,
    review,
    web,
)
from guardrail_hub.cli import main
from guardrail_hub.config import HubConfig, MeasureConfig, ServerConfig
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.history import series as history_series
from guardrail_hub.models import Measurement, RepoEntry
from guardrail_hub.store import RepoStore
from guardrail_hub.web import create_app


def _config(repo: Path, cache: Path) -> HubConfig:
    return HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=cache),
    )


@dataclass(frozen=True)
class World:
    config: HubConfig
    store: RepoStore
    entry: RepoEntry
    pre_kit: str
    adopted: str
    grown: str
    measured_in_backfill: int


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> World:
    root = tmp_path_factory.mktemp("measured")
    repo, (pre_kit, adopted, grown) = make_measurable_repo(root)
    config = _config(repo, root / "cache")
    store = RepoStore(config)
    count = store.measuring.backfill()
    return World(config, store, config.repos[0], pre_kit, adopted, grown, count)


def test_backfill_gives_every_adopted_commit_a_history_point(world: World) -> None:
    points = world.store.history(world.entry)

    assert world.measured_in_backfill == 3  # two measured, one cached "not adopted"
    assert [(p.sha, p.status) for p in points] == [
        (world.adopted, "measured"),
        (world.grown, "measured"),
    ]
    assert [p.metrics["size"]["total_modules"] for p in points] == [3, 4]


def test_history_points_drop_per_entity_detail_but_keep_trend_data(world: World) -> None:
    newest = world.store.history(world.entry)[-1].metrics

    assert "functions" not in newest and "domain_models" not in newest
    assert newest["modules"]["mini.store"]["sloc"] == 1  # per-module trends still chart
    full = measure.load(world.config.measure.dir, world.entry, world.grown)
    assert full is not None and "mini.api.handle" in full.metrics["functions"]


def test_current_snapshot_is_the_hub_measurement_of_head(world: World) -> None:
    snapshot = world.store.snapshot(world.entry)

    assert snapshot.source == "hub"
    assert snapshot.status.error == ""
    assert snapshot.measurement_status == "measured"
    assert {row.name for row in snapshot.components} == {"Api", "Core", "Store"}
    assert world.store.quality(world.entry).get("error") is None


def test_comparison_reads_measured_revisions_and_names_the_new_dependency(world: World) -> None:
    result = world.store.comparison(world.entry, world.adopted, world.grown)

    assert result["error"] == ""
    assert (result["base"], result["head"]) == (world.adopted, world.grown)
    assert [(e["target"], e["status"]) for e in result["edges"]] == [("Api -> Store", "new")]
    assert not result["blocked"]  # the fixture enables no enforcement


def test_comparison_names_the_new_module_only_one_other_imports(world: World) -> None:
    result = world.store.comparison(world.entry, world.adopted, world.grown)

    # Context, not a finding: mini.store arrived with one importer.
    assert result["shape"]["single_importer"] == [{"target": "mini.store", "importer": "mini.api"}]
    assert result["shape"]["relieved"] == []


def test_a_split_made_to_shorten_a_function_is_shown_with_the_finding_it_resolved(
    tmp_path: Path,
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    steps = "".join(f"    x += {i}\n" for i in range(90))
    commit_files(
        repo, {"src/mini/core.py": f"def double(x: int) -> int:\n{steps}    return 2 * x\n"}, "long"
    )
    long = gitio.head_sha(repo)
    thirds = "".join(
        f"\n\ndef _{name}(x: int) -> int:\n"
        + "".join(f"    x += {i}\n" for i in range(30))
        + "    return x\n"
        for name in "abc"
    )
    split = "def double(x: int) -> int:\n    return 2 * _c(_b(_a(x)))\n" + thirds
    commit_files(repo, {"src/mini/core.py": split}, "split to get under the threshold")
    config = _config(repo, tmp_path / "cache")

    result = RepoStore(config).comparison(config.repos[0], long, gitio.head_sha(repo))

    (finding,) = result["violations"]
    assert (finding["metric"], finding["status"]) == ("function_length", "resolved")
    assert (finding["before"], finding["after"]) == (92, 2)
    # The number moved; the report says where the code went, and blocks nothing.
    (relieved,) = result["shape"]["relieved"]
    assert relieved["target"] == "mini.core.double"
    assert relieved["added"] == ["mini.core._a", "mini.core._b", "mini.core._c"]
    assert not result["blocked"]
    # The page says what the command line says, the longest parameter list included.
    store = RepoStore(config)
    page = TestClient(create_app(config, lambda _: store)).get(
        f"/repos/mini/changes?base={long}&head={gitio.head_sha(repo)}"
    )
    assert "Longest parameter list among the 3 new functions: 1, on" in page.text
    assert "<code>mini.core._a</code>" in page.text


_SHARED_PRIVATE = {
    "src/mini/_rows.py": "class _Rows:\n    pass\n",
    "src/mini/core.py": (
        "from mini._rows import _Rows\n\n\ndef double(x: int) -> int:\n"
        + "    return 2 * x if _Rows else x\n"
    ),
    "src/mini/api.py": (
        "from mini._rows import _Rows\nfrom mini.core import double\n\n\n"
        + "def handle(x: int) -> int:\n    return double(x) if _Rows else x\n"
    ),
}


def _seams_at_head(repo: Path, cache: Path) -> tuple[dict, RepoStore, HubConfig]:
    config = _config(repo, cache)
    store = RepoStore(config)
    measured = store.measuring.measurement(config.repos[0], gitio.head_sha(repo))
    assert measured is not None and measured.metrics is not None
    return measured.metrics["seams"], store, config


def test_a_declared_multi_file_module_shares_its_privates_and_outsiders_still_count(
    tmp_path: Path,
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, _SHARED_PRIVATE, "core and api both use a private class")
    undeclared, _, _ = _seams_at_head(repo, tmp_path / "before")
    declared = mini_architecture() + '\n[seams.modules]\nrows = ["mini.core", "mini._rows"]\n'
    commit_files(repo, {"docs/architecture.toml": declared}, "core and _rows are one module")

    seams, store, config = _seams_at_head(repo, tmp_path / "after")

    assert undeclared["cross_module_private_refs"] == 2  # a file is a module until declared
    assert undeclared["internal_private_refs"] == 0
    # core's import is internal now; api is outside the module and still reaches in.
    assert seams["cross_module_private_refs"] == 1
    assert seams["cross_module_private_detail"] == ["mini.api -> mini._rows._Rows"]
    assert seams["internal_private_detail"] == ["rows: mini.core -> mini._rows._Rows"]
    assert seams["module_errors"] == []
    assert store.findings_coverage(config.repos[0]).state == "current"


def test_a_file_declared_in_two_modules_makes_the_policy_invalid_not_the_count_wrong(
    tmp_path: Path,
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    twice = (
        mini_architecture()
        + '\n[seams.modules]\nrows = ["mini.core", "mini._rows"]\nalso = ["mini.core"]\n'
    )
    commit_files(repo, {**_SHARED_PRIVATE, "docs/architecture.toml": twice}, "declared twice")
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    store.measuring.backfill()

    coverage = store.findings_coverage(config.repos[0])

    assert coverage.state == "invalid"
    assert "mini.core is in two [seams.modules] entries: also and rows" in coverage.error


def test_comparison_against_an_unmeasurable_revision_reports_why(world: World) -> None:
    result = world.store.comparison(world.entry, world.pre_kit, world.grown)

    # no committed snapshot to fall back on, so the failed measurement explains itself
    assert result["error"] == f"cannot measure {world.pre_kit[:12]}: {measure.NOT_ADOPTED}"


def test_repo_page_and_history_endpoint_serve_measured_commits(world: World) -> None:
    client = TestClient(create_app(world.config, lambda config: world.store))

    page = client.get("/repos/mini")
    data = client.get("/repos/mini/history.json?keys=size.total_modules").json()

    assert page.status_code == 200
    assert "2 measured commits on main" in page.text
    assert "measured by the hub at" in page.text
    assert data["shas"] == [world.adopted, world.grown]
    assert data["series"]["size.total_modules"] == [3, 4]


def test_changes_page_lists_the_dependency_finding(world: World) -> None:
    client = TestClient(create_app(world.config, lambda config: world.store))

    page = client.get(f"/repos/mini/changes?base={world.adopted}&head={world.grown}")

    assert page.status_code == 200
    assert "Api -&gt; Store" in page.text
    assert "no exception recorded" in page.text
    assert "What this change adds" in page.text and "module with one importer" in page.text


def test_default_comparison_is_the_previous_commit_before_anything_is_measured(
    tmp_path: Path,
) -> None:
    repo, (_, adopted, grown) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    client = TestClient(create_app(config, lambda config: store))  # no lifespan: no backfill

    result = client.get("/repos/mini/changes.json").json()

    # a cold start has no chart points to pick a base from; git still knows
    assert result["error"] == ""
    assert (result["base"], result["head"]) == (adopted, grown)
    assert [(e["target"], e["status"]) for e in result["edges"]] == [("Api -> Store", "new")]


def test_default_comparison_of_a_first_commit_says_there_is_no_baseline(world: World) -> None:
    client = TestClient(create_app(world.config, lambda config: world.store))

    result = client.get(f"/repos/mini/changes.json?head={world.pre_kit}").json()
    page = client.get(f"/repos/mini/changes?head={world.pre_kit}")

    assert result["base"] == ""
    assert "no baseline" in result["error"]
    assert page.status_code == 200 and "no baseline" in page.text


def test_default_comparison_never_passes_the_head_parameter_to_git_as_an_option(
    world: World, tmp_path: Path
) -> None:
    client = TestClient(create_app(world.config, lambda config: world.store))
    planted = tmp_path / "planted"

    result = client.get("/repos/mini/changes.json", params={"head": f"--output={planted}"}).json()
    missing = client.get("/repos/mini/changes.json", params={"head": "no-such-branch"}).json()

    assert result["error"] == "invalid revision"
    assert not planted.exists()
    # a revision git cannot resolve is its own error, not "no baseline"
    assert missing["error"] and "no baseline" not in missing["error"]


def test_default_base_without_hub_measurement_is_the_snapshot_before_head(
    tmp_path: Path,
) -> None:
    repo, shas = make_measurable_repo(tmp_path)
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),), server=ServerConfig()
    )
    store, entry = RepoStore(config), config.repos[0]

    result = store.comparison(entry, "", shas[0])

    assert result["base"] == "" and "no baseline" in result["error"]


def test_comparison_with_a_pre_adoption_revision_names_the_borrowed_config(
    tmp_path: Path,
) -> None:
    repo, (pre_kit, _, _) = make_measurable_repo(tmp_path)
    commit_files(
        repo, {"docs/architecture.toml": mini_architecture(with_store=True) + MINI_POLICY}, "policy"
    )
    tip = git(repo, "rev-parse", "HEAD").strip()
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    store.measuring.backfill(pre_adoption=True)

    result = store.comparison(entry, pre_kit, tip)
    points = store.history(entry)

    assert result["error"] == ""
    assert result["config_from"] == {"base": tip, "head": ""}
    assert any(f"architecture.toml of {tip[:12]}" in w for w in result["warnings"])
    # what the tip decided shows up as a change, not as something always there
    assert {"budgets", "enforce_new_edges"} <= {row["key"] for row in result["configuration"]}
    assert [row["status"] for row in result["evidence_changes"]] == ["added"]
    assert (points[0].sha, points[0].borrowed_config) == (pre_kit, tip)
    borrowed_from = history_series(points, [])["config_from"]
    assert (borrowed_from[0], borrowed_from[-1]) == (tip, "")
    across = TestClient(create_app(config, lambda config: store)).get("/compare/history.json")
    assert across.json()["repos"]["mini"]["config_from"] == borrowed_from


def test_trend_heading_counts_failed_measurements_apart_from_measured(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {"src/mini/core.py": "def broken(:\n"}, "break the parser")
    commit_files(
        repo, {"src/mini/core.py": "def double(x: int) -> int:\n    return 2 * x\n"}, "fix"
    )
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    store.measuring.backfill()

    page = TestClient(create_app(config, lambda config: store)).get("/repos/mini")

    assert "3 measured commits on main, 1 could not be measured" in page.text


def test_unmeasured_repo_renders_a_not_yet_badge_then_fills_in(tmp_path: Path) -> None:
    repo, (_, adopted, grown) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]

    before = store.snapshot(entry)
    assert not before.has_metrics
    assert "not measured yet" in before.status.error
    assert store.history(entry) == ()

    outcomes: list[tuple[str, str, str]] = []
    store.measuring.backfill("mini", on_result=lambda *row: outcomes.append(row))

    # a landed measurement invalidates the cached views without a refresh
    assert store.snapshot(entry).source == "hub"
    assert [p.sha for p in store.history(entry)] == [adopted, grown]
    assert outcomes[0] == ("mini", grown, "measured")  # newest first
    assert outcomes[-1][2] == measure.NOT_ADOPTED


def test_committed_snapshot_stands_in_until_the_hub_has_measured(tmp_path: Path) -> None:
    repo, (_, adopted, grown) = make_measurable_repo(tmp_path)
    commit_snapshot(repo, make_metrics(size={"total_sloc": 999}), "kit < 1.7 snapshot")
    with_snapshot = git(repo, "rev-parse", "HEAD").strip()
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]

    assert store.snapshot(entry).source == "committed"
    assert store.snapshot(entry).metrics["size"]["total_sloc"] == 999  # type: ignore[index]

    # the kit 1.7 upgrade: the snapshot leaves the tree, so later commits wait
    git(repo, "rm", "-q", "docs/generated/metrics.json")
    git(repo, "commit", "-q", "-m", "stop committing the snapshot", "--no-verify")
    upgraded = git(repo, "rev-parse", "HEAD").strip()

    points = store.history(entry)

    # commits before the first snapshot are dropped, not shown as gaps
    assert [(p.sha, p.status) for p in points] == [
        (with_snapshot, "measured"),
        (upgraded, "pending"),
    ]
    assert adopted not in [p.sha for p in points] and grown not in [p.sha for p in points]
    assert "not measured yet" in store.snapshot(entry).status.error


def test_disabled_measurement_never_runs_the_analyzer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = HubConfig(repos=(RepoEntry(name="mini", path=repo),), server=ServerConfig())
    store = RepoStore(config)

    def explode(*args: object, **kwargs: object) -> Measurement:
        raise AssertionError("the analyzer must not run when [measure] is off")

    monkeypatch.setattr(measure, "measure", explode)

    assert store.measuring.backfill() == 0
    assert store.measuring.measurement(config.repos[0], "a" * 40) is None
    assert "no metrics.json" in store.snapshot(config.repos[0]).status.error


def test_stopped_store_starts_no_measuring(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    store = RepoStore(_config(repo, tmp_path / "cache"))

    store.measuring.stop()

    assert store.measuring.backfill() == 0


@dataclass(frozen=True)
class SlowAnalyzer:
    """An analyzer that never finishes: where it says it started, and where
    the hub exports the commits it is given."""

    started: Path
    exports: Path

    def running(self) -> bool:
        """Whether the analyzer process is still there (False before it starts)."""
        if not self.started.exists():
            return False
        try:
            os.kill(int(self.started.read_text(encoding="utf-8")), 0)
        except ProcessLookupError:
            return False
        return True

    def end(self) -> None:
        """End the analyzer, so a test that fails leaves nothing waiting on it."""
        if self.running():
            os.kill(int(self.started.read_text(encoding="utf-8")), signal.SIGKILL)


def _slow_analyzer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SlowAnalyzer:
    slow = SlowAnalyzer(started=tmp_path / "analyzer.pid", exports=tmp_path / "exports")
    slow.exports.mkdir()
    kit = tmp_path / "kit"
    (kit / "scripts").mkdir(parents=True)
    script = (
        "import os, pathlib, time\n"
        f"started = pathlib.Path({str(slow.started)!r})\n"
        "written = started.with_suffix('.tmp')\n"
        "written.write_text(str(os.getpid()))\n"
        "os.replace(written, started)  # never there half written\n"
        "time.sleep(600)\n"
    )
    (kit / "scripts" / "measure.py").write_text(script, encoding="utf-8")
    monkeypatch.setattr(measure, "kit_root", lambda: kit)
    monkeypatch.setattr(tempfile, "tempdir", str(slow.exports))
    return slow


@contextmanager
def _pass_in_a_thread(store: RepoStore) -> Iterator[threading.Thread]:
    """A measuring pass on a thread of its own, ended whatever the test does."""
    worker = threading.Thread(target=store.measuring.backfill)
    worker.start()
    try:
        yield worker
    finally:
        store.measuring.stop()
        worker.join(timeout=10)


def _stopped_within(store: RepoStore, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not store.measuring.stop():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def test_a_stopped_pass_ends_its_analyzer_and_removes_its_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two commits to measure: the newest never finishes, and the other waits.
    repo, _ = make_measurable_repo(tmp_path)
    store = RepoStore(_config(repo, tmp_path / "cache"))
    slow = _slow_analyzer(tmp_path, monkeypatch)

    with _pass_in_a_thread(store):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not slow.started.exists():
            time.sleep(0.02)
        was_running = slow.running()
        asked = store.measuring.stop()
        stopped = _stopped_within(store, 10)
        left = (slow.running(), list(slow.exports.iterdir()))

    assert was_running and asked is False  # asking does not wait for the pass
    assert stopped
    assert left == (False, [])
    assert not list((tmp_path / "cache").rglob("*.json*"))  # nothing was measured


def test_a_stopping_hub_waits_for_the_measuring_pass_before_it_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The web server ends the process as soon as the app's shutdown returns,
    # so what is true at that moment is all that counts: read it there, before
    # the event loop closes and joins its threads anyway.
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    slow = _slow_analyzer(tmp_path, monkeypatch)
    app = create_app(config, lambda _: store)

    async def stop_while_measuring() -> tuple[bool, bool, list[Path]]:
        try:
            async with asyncio.timeout(20):
                async with app.router.lifespan_context(app):
                    while not slow.started.exists():
                        await asyncio.sleep(0.02)
                    was_running = slow.running()
                return was_running, slow.running(), list(slow.exports.iterdir())
        finally:
            store.measuring.stop()  # a test that fails inside the app must not leave a pass

    was_running, still_running, left = asyncio.run(stop_while_measuring())

    assert was_running
    assert not still_running
    assert left == []


def _started(slow: SlowAnalyzer, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not slow.started.exists():
        time.sleep(0.02)
    return slow.running()


def test_a_stopping_store_ends_a_measurement_a_request_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A comparison of two commits measures them itself, outside any pass.
    repo, (_, _, head) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    slow = _slow_analyzer(tmp_path, monkeypatch)
    answers: list[Measurement | None] = []
    asking = threading.Thread(
        target=lambda: answers.append(store.measuring.measurement(config.repos[0], head))
    )

    asking.start()
    try:
        was_running = _started(slow)
        asked = store.measuring.stop()
        stopped = _stopped_within(store, 10)
        left = (slow.running(), list(slow.exports.iterdir()))
    finally:
        store.measuring.stop()
        slow.end()
        asking.join(timeout=10)

    assert was_running and asked is False  # not done while its analyzer runs
    assert stopped
    assert left == (False, [])
    (answer,) = answers
    assert answer is not None and answer.status == "failed"
    assert not list((tmp_path / "cache").rglob("*"))  # nothing cached, nothing noted


def test_a_stopped_store_measures_nothing_a_request_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nothing waits for a measurement begun after the stop was answered.
    repo, (_, _, head) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    slow = _slow_analyzer(tmp_path, monkeypatch)

    stopped = store.measuring.stop()
    try:
        answer = store.measuring.measurement(config.repos[0], head)
    finally:
        slow.end()

    assert stopped
    assert answer is not None and (answer.status, answer.error) == ("failed", "the hub is stopping")
    assert (slow.started.exists(), list(slow.exports.iterdir())) == (False, [])
    assert store.measuring.stop()  # and nothing is left counted as running


@pytest.mark.parametrize(
    ("ended_by", "still_to_measure"),
    [
        # The whole service being stopped: no pass has been through the commit.
        ("TERM", 1),
        # The machine ending it (out of memory): a pass has, and may again.
        ("KILL", 0),
    ],
)
def test_an_analyzer_ended_with_the_hub_leaves_its_commit_to_measure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended_by: str, still_to_measure: int
) -> None:
    # A stop of the service signals the analyzer as well as the hub, and the
    # analyzer dies before the hub has been told to stop anything.
    repo, (_, _, head) = make_measurable_repo(tmp_path)
    entry = _config(repo, tmp_path / "cache").repos[0]
    slow = _slow_analyzer(tmp_path, monkeypatch)
    answers: list[Measurement] = []
    measuring = threading.Thread(
        target=lambda: answers.append(measure.measure(tmp_path / "cache", entry, head))
    )

    measuring.start()
    try:
        was_running = _started(slow)
        os.kill(int(slow.started.read_text(encoding="utf-8")), getattr(signal, f"SIG{ended_by}"))
        measuring.join(timeout=10)  # the signal ends it, not the clean-up below
    finally:
        slow.end()
        measuring.join(timeout=10)

    assert was_running
    assert [a.status for a in answers] == ["failed"]
    assert measure.pending(tmp_path / "cache", entry, head, 1) == still_to_measure


@pytest.mark.parametrize(
    ("at", "ended_by", "still_to_measure"),
    [
        # Reading the commit's config, then exporting its tree: the two steps
        # before the analyzer starts.
        ("ls-tree", "TERM", 1),
        ("archive", "TERM", 1),
        ("archive", "HUP", 1),
        ("archive", "INT", 1),
        ("archive", "KILL", 0),
    ],
)
def test_git_ended_with_the_hub_leaves_its_commit_to_measure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str, ended_by: str, still_to_measure: int
) -> None:
    # A stop of the service can land while git is still exporting the commit:
    # git dies of the signal before the hub has been told to stop anything.
    repo, (_, _, head) = make_measurable_repo(tmp_path)
    entry = _config(repo, tmp_path / "cache").repos[0]
    real_git = shutil.which("git")
    stub = tmp_path / "bin" / "git.py"
    stub.parent.mkdir()
    stub.write_text(
        "import os, signal, sys\n"
        f"ended_by = signal.SIG{ended_by}\n"
        f"if sys.argv[1] == {at!r}:\n"
        # A test run started with the signal ignored (nohup, a shell's "&")
        # hands that on to every child. The service's git dies of the signal.
        "    if ended_by != signal.SIGKILL:\n"
        "        signal.signal(ended_by, signal.SIG_DFL)\n"
        "    os.kill(os.getpid(), ended_by)\n"
        f"os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    fake = stub.with_name("git")
    fake.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(stub))} "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)

    with monkeypatch.context() as patched:
        patched.setenv("PATH", str(fake.parent), prepend=os.pathsep)
        answer = measure.measure(tmp_path / "cache", entry, head)

    assert answer.status == "failed"
    assert f"git {at}" in answer.error and "was ended by signal" in answer.error
    assert measure.pending(tmp_path / "cache", entry, head, 1) == still_to_measure


def test_measuring_loads_where_a_stop_signal_does_not_exist() -> None:
    """Windows has no SIGHUP: the hub must still start there."""
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import signal; vars(signal).pop('SIGHUP', None); import guardrail_hub.measure",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert loaded.returncode == 0, loaded.stderr


def test_a_stopping_hub_gives_up_on_a_pass_that_does_not_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    in_pass = threading.Event()
    release = threading.Event()

    def held(*args: object, **kwargs: object) -> int:
        in_pass.set()
        release.wait(timeout=10)
        return 0

    monkeypatch.setattr(store.measuring, "_backfill_repo", held)
    monkeypatch.setattr(web, "STOP_GRACE_S", 0.2)
    app = create_app(config, lambda _: store)

    async def stop_with_a_pass_held() -> float:
        try:
            async with asyncio.timeout(20):
                async with app.router.lifespan_context(app):
                    while not in_pass.is_set():
                        await asyncio.sleep(0.02)
                    began = time.monotonic()
                return time.monotonic() - began
        finally:
            release.set()

    with caplog.at_level("WARNING", logger="guardrail_hub.web"):
        took = asyncio.run(stop_with_a_pass_held())

    assert 0.2 <= took < 5
    assert "measuring had not stopped" in caplog.text


def test_head_parked_on_a_feature_branch_is_measured_too(tmp_path: Path) -> None:
    repo, (_, adopted, grown) = make_measurable_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "feature")
    git(repo, "commit", "-q", "--allow-empty", "-m", "work in progress", "--no-verify")
    feature_head = git(repo, "rev-parse", "HEAD").strip()
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]

    store.measuring.backfill()

    # the card shows HEAD, which the mainline walk never reaches
    assert store.snapshot(entry).source == "hub"
    assert measure.load(config.measure.dir, entry, feature_head) is not None
    assert [p.sha for p in store.history(entry)] == [adopted, grown]  # trends stay mainline


def test_backfill_requested_during_a_pass_is_coalesced_into_one_more_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    store = RepoStore(_config(repo, tmp_path / "cache"))
    rounds: list[int] = []
    nested: list[int] = []

    def fake_backfill(*args: object, **kwargs: object) -> int:
        rounds.append(len(rounds))
        if len(rounds) == 1:  # three refresh clicks arrive while the pass runs
            nested.extend(store.measuring.backfill() for _ in range(3))
        return 0

    monkeypatch.setattr(measure, "backfill", fake_backfill)
    monkeypatch.setattr(measure, "load", lambda *args: Measurement(sha="x", status="measured"))

    store.measuring.backfill()

    assert nested == [0, 0, 0]  # none of them waited or ran its own pass
    # The running pass gave way after the repo it was in, then went round once
    # more, not three times. A whole pass asks for each repo's commits three
    # times over: the newest, the recent, then all.
    assert len(rounds) == 1 + 3


def test_scan_reports_a_failed_head_measurement_as_a_badge(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    entry = RepoEntry(name="mini", path=repo, family="test")
    failed = Measurement(sha="x", status="failed", error="measure: cannot measure: SyntaxError")

    snapshot = repo_scan.scan(entry, failed, measuring=True)

    assert not snapshot.has_metrics
    assert snapshot.status.error == "cannot measure HEAD: measure: cannot measure: SyntaxError"


def test_read_revision_prefers_the_callers_measurement(tmp_path: Path) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    entry = RepoEntry(name="mini", path=repo, family="test")

    result = review.read_revision(
        entry, "main", lambda sha: Measurement(sha=sha, status="measured", metrics={"schema": 1})
    )

    assert result == {"sha": grown, "metrics": {"schema": 1}, "config_from": ""}


def test_startup_and_refresh_measure_in_the_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    started: list[str | None] = []
    twice = threading.Event()

    def asked(name: str | None = None, **kwargs: object) -> int:
        started.append(name)
        if len(started) == 2:
            twice.set()
        return 0

    def recording(config: HubConfig) -> RepoStore:
        store = RepoStore(config)
        monkeypatch.setattr(store.measuring, "backfill", asked)
        return store

    with TestClient(create_app(config, recording)) as client:
        response = client.post("/repos/mini/refresh", follow_redirects=False)
        assert response.status_code == 303
        assert twice.wait(timeout=10)

    assert sorted(started, key=str) == [None, "mini"]  # the startup pass, then the refresh


def test_cli_measure_fills_the_cache_and_reports_each_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, (pre_kit, adopted, grown) = make_measurable_repo(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text(
        f'[[repos]]\nname = "mini"\npath = "{repo}"\n\n'
        + f'[measure]\nenabled = false\ndir = "{tmp_path / "cache"}"\n',
        encoding="utf-8",
    )

    assert main(["measure", "--config", str(config), "--no-fetch"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"mini {grown[:12]} measured"
    assert out[1] == f"mini {adopted[:12]} measured"
    assert out[2].startswith(f"mini {pre_kit[:12]} the kit was not adopted")
    assert out[3].startswith("3 commit(s) measured into")
    entry = RepoEntry(name="mini", path=repo)
    assert measure.load(tmp_path / "cache", entry, grown) is not None

    assert main(["measure", "--config", str(config), "--no-fetch", "--pre-adoption"]) == 0
    assert f"mini {pre_kit[:12]} measured" in capsys.readouterr().out


def test_cli_measure_rejects_an_unregistered_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[[repos]]\nname = "mini"\npath = "/nowhere"\n', encoding="utf-8")

    assert main(["measure", "--config", str(config), "--repo", "ghost"]) == 1
    assert "not in the registry" in capsys.readouterr().err


def test_changes_page_says_what_to_do_about_a_blocked_dependency(tmp_path: Path) -> None:
    repo, (_, adopted, _) = make_measurable_repo(tmp_path)
    commit_files(
        repo, {"docs/architecture.toml": mini_architecture(with_store=True) + MINI_POLICY}, "policy"
    )
    tip = git(repo, "rev-parse", "HEAD").strip()
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)
    store.measuring.backfill()

    page = TestClient(create_app(config, lambda config: store)).get(
        f"/repos/mini/changes?base={adopted}&head={tip}"
    )

    assert page.status_code == 200
    assert "This change is blocked" in page.text
    assert "<code>Api -&gt; Store</code> component_edge" in page.text
    assert "docs/architecture-exceptions/" in page.text
    assert "limit" not in page.text.split("This change is blocked")[1].split("</div>")[0]


# ── The order of a measuring pass ──────────────────────────────────────


def _fleet(root: Path) -> tuple[HubConfig, dict[str, list[str]]]:
    """Three repos of three mainline commits each, and each repo's shas, oldest first."""
    repos = {name: make_measurable_repo(root / name) for name in ("a", "b", "c")}
    config = HubConfig(
        repos=tuple(RepoEntry(name=name, path=repo) for name, (repo, _) in repos.items()),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=root / "cache"),
    )
    return config, {name: shas for name, (_, shas) in repos.items()}


def test_a_pass_measures_every_repo_s_newest_commit_before_any_repo_s_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, shas = _fleet(tmp_path)
    store = RepoStore(config)
    landed: list[tuple[str, str]] = []

    def stop_after_one_each(repo: str, sha: str, _outcome: str) -> None:
        landed.append((repo, sha))
        if len(landed) == len(config.repos):
            store.measuring.stop()

    assert store.measuring.backfill(on_result=stop_after_one_each) == 3

    # One measurement per repo, and the fleet is current: nothing is "unmeasured".
    assert landed == [(name, shas[name][-1]) for name in ("a", "b", "c")]
    covered = [store.findings_coverage(entry) for entry in store.entries]
    assert [(c.state, c.measured) for c in covered] == [
        ("current", shas[name][-1]) for name in ("a", "b", "c")
    ]
    # Two commits of each are still to measure, and the answer says what that leaves open.
    assert [c.pending for c in covered] == [2, 2, 2]
    assert covered[0].provisional().startswith("2 mainline commits still to measure")
    assert covered[0].current and covered[0].describe() == ""
    assert not covered[0].complete

    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "".join(f'[[repos]]\nname = "{e.name}"\npath = "{e.path}"\n' for e in config.repos)
        + f'[measure]\ndir = "{config.measure.dir}"\n',
        encoding="utf-8",
    )
    cli = ["findings", "--config", str(config_file)]
    # Not an answer yet, for the plain list either: the dependency each tip
    # added reads as standing with nothing older measured, so it is not listed.
    assert main([*cli, "--json"]) == 3
    partly = capsys.readouterr()
    assert "a: 2 mainline commits still to measure" in partly.err
    assert (json.loads(partly.out)["complete"], json.loads(partly.out)["findings"]) == (False, [])
    assert main([*cli, "--new"]) == 3

    # The pass that follows takes the rest, and nothing stays provisional.
    rest = RepoStore(config)
    assert rest.measuring.backfill() == 6
    settled = [rest.findings_coverage(entry) for entry in rest.entries]
    assert [(c.pending, c.provisional()) for c in settled] == [(0, "")] * 3
    capsys.readouterr()
    assert main([*cli, "--json"]) == 0
    whole = json.loads(capsys.readouterr().out)
    assert whole["complete"] is True
    assert [(f["repo"], f["metric"], f["target"], f["status"]) for f in whole["findings"]] == [
        (name, "component_edge", "Api -> Store", "new") for name in ("a", "b", "c")
    ]
    assert main([*cli, "--new"]) == 0


def test_a_parked_head_waits_for_the_mainline_and_delays_no_other_repo_s_tip(
    tmp_path: Path,
) -> None:
    config, shas = _fleet(tmp_path)
    parked_repo = config.repos[0].path
    git(parked_repo, "checkout", "-q", "-b", "feature")
    git(parked_repo, "commit", "-q", "--allow-empty", "-m", "work in progress", "--no-verify")
    parked = git(parked_repo, "rev-parse", "HEAD").strip()
    landed: list[tuple[str, str]] = []

    RepoStore(config).measuring.backfill(
        on_result=lambda repo, sha, _outcome: landed.append((repo, sha))
    )

    assert landed[:3] == [(name, shas[name][-1]) for name in ("a", "b", "c")]
    mainline = {(name, sha) for name, repo_shas in shas.items() for sha in repo_shas}
    assert set(landed[:-1]) == mainline and landed[-1] == ("a", parked)


def test_a_stopped_pass_leaves_the_parked_head_unmeasured(tmp_path: Path) -> None:
    repo, (pre_kit, _, _) = make_measurable_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "feature")
    git(repo, "commit", "-q", "--allow-empty", "-m", "work in progress", "--no-verify")
    parked = git(repo, "rev-parse", "HEAD").strip()
    config = _config(repo, tmp_path / "cache")
    store = RepoStore(config)

    def stop_at_the_end_of_the_mainline(_repo: str, sha: str, _outcome: str) -> None:
        if sha == pre_kit:
            store.measuring.stop()

    store.measuring.backfill(on_result=stop_at_the_end_of_the_mainline)

    assert measure.load(config.measure.dir, config.repos[0], parked) is None


def test_the_repo_page_says_when_its_findings_wait_for_the_history(tmp_path: Path) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    measure.measure(config.measure.dir, config.repos[0], grown)

    partly = TestClient(create_app(config)).get("/repos/mini").text
    RepoStore(config).measuring.backfill()
    settled = TestClient(create_app(config)).get("/repos/mini").text

    # "No findings at the tip" is on the page, and must not be read alone.
    assert "2 mainline commits still to measure: a dependency added in the window" in partly
    assert "a dependency that did is not listed" in partly
    assert "still to measure" not in settled


def test_a_repo_with_nothing_measured_counts_what_is_pending_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    counted: list[str] = []
    count = measure.pending

    def counting(cache: Path, entry: RepoEntry, ref: str, limit: int) -> int:
        counted.append(ref)
        return count(cache, entry, ref, limit)

    monkeypatch.setattr(measure, "pending", counting)

    answers = [store.findings_coverage(entry).pending for _ in range(3)]

    assert (answers, len(counted)) == ([3, 3, 3], 1)


def test_a_checkout_that_comes_back_has_its_pending_commits_counted_again(
    tmp_path: Path,
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    away = tmp_path / "moved-away"

    before = store.findings_coverage(entry).pending
    repo.rename(away)
    during = store.findings_coverage(entry).pending
    away.rename(repo)  # back at the same commit, with nothing measured since
    after = store.findings_coverage(entry).pending

    # Nothing is claimed about a repo that cannot be read, and what was known
    # before it went is not taken for what is true now it is back.
    assert (before, during, after) == (3, 0, 3)


def _away_for_one_call(monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> None:
    """Make the next call of ``owner.name`` fail as it does while the checkout
    is away. The call after that is the real one again."""
    real = getattr(owner, name)

    def away(*_: object, **__: object) -> object:
        monkeypatch.setattr(owner, name, real)
        raise RepoAccessError("the checkout went away")

    monkeypatch.setattr(owner, name, away)


def test_a_count_that_fails_is_not_taken_for_nothing_left_to_measure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The checkout goes away between the read of its tip and the count of
    # what is still to measure, and is back, unchanged, for the next read.
    repo, (_, _, head) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    measure.measure(config.measure.dir, entry, head)

    _away_for_one_call(monkeypatch, measure, "pending")
    during = store.findings_coverage(entry)
    after = store.findings_coverage(entry)

    assert not during.complete
    assert (after.state, after.pending, after.complete) == ("current", 2, False)


def test_a_history_that_cannot_be_read_is_not_taken_for_a_repo_with_nothing_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The checkout goes away after the count, while its commits are read, and
    # is back, unchanged and still fully measured, for the next read.
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    RepoStore(config).measuring.backfill(pre_adoption=True)
    store, entry = RepoStore(config), config.repos[0]

    _away_for_one_call(monkeypatch, history, "mine_measured")
    during = store.findings_coverage(entry)
    after = store.findings_coverage(entry)

    assert during.state == "unmeasured"
    assert (after.state, after.pending, after.complete) == ("current", 0, True)


@pytest.mark.parametrize(
    ("view", "read_by", "reader"),
    [
        ("ledger", budget_ledger, "mine_ledger"),
        ("coupling", coupling, "mine_coupling"),
        ("hotspots", hotspots, "mine_hotspots"),
        ("mainline_commits", gitio, "mainline_subjects"),
    ],
)
def test_a_view_of_the_branch_that_cannot_be_read_is_asked_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str, read_by: object, reader: str
) -> None:
    # Each is kept by the branch's tip, which an outage does not move: an
    # empty answer kept from one would stand until the next commit.
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    real = getattr(read_by, reader)
    asked: list[object] = []

    def counted(*args: object, **more: object) -> object:
        asked.append(args)
        return real(*args, **more)

    _away_for_one_call(monkeypatch, read_by, reader)
    during = getattr(store, view)(entry)
    monkeypatch.setattr(read_by, reader, counted)
    after = getattr(store, view)(entry)

    # The ledger says it was not read: empty there means limits never changed.
    assert during == (None if view == "ledger" else ())
    assert len(asked) == 1
    assert after == getattr(RepoStore(config), view)(entry)


# A reader that makes an ordinary result of a failed read leaves the store
# nothing to tell it by. In each test the checkout is gone for one call inside
# the reader, and the second read, with nothing refreshed, is the true one.


@pytest.mark.parametrize("reads", ["tree_blobs", "blob_bytes"])
def test_a_ledger_walk_that_loses_a_commit_is_not_kept_as_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads: str
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    declared = "component_cycles = 0"
    for cycles in (2, 4, 2):  # raised, then lowered again
        budgets = f"{declared}\nmodule_cycles = {cycles}"
        config_text = mini_architecture(with_store=True).replace(declared, budgets)
        commit_files(repo, {"docs/architecture.toml": config_text})

    away_during_one_call(monkeypatch, gitio, reads, repo)
    during = store.ledger(entry)
    after = store.ledger(entry)

    assert during is None
    assert after is not None
    assert [(event.key, event.old, event.new) for event in after] == [
        ("module_cycles", None, 2),
        ("module_cycles", 2, 4),
        ("module_cycles", 4, 2),
    ]


def test_the_ledger_page_names_a_repo_it_could_not_read_and_does_not_call_it_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    declared = "component_cycles = 0"
    raised = mini_architecture(with_store=True).replace(declared, "component_cycles = 3")
    commit_files(repo, {"docs/architecture.toml": raised}, "raise a budget")
    still_on_its_limits = "still on the limits it adopted with"

    with TestClient(create_app(config)) as client:
        away_during_one_call(monkeypatch, gitio, "tree_blobs", repo)
        during = client.get("/ledger").text
        after = client.get("/ledger").text

    assert "<h2>Not read</h2>" in during and '<a href="/repos/mini">mini</a>' in during
    assert still_on_its_limits not in during and "component_cycles" not in during
    assert "<h2>Not read</h2>" not in after and "component_cycles" in after


def test_a_config_that_could_not_be_read_leaves_what_git_said_of_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    git(repo, "checkout", "-q", "-b", "topic")
    (repo / "src/mini/core.py").write_text("EDITED = 1\n", encoding="utf-8")
    read_text = Path.read_text

    def refused(path: Path, *args: Any, **more: Any) -> str:
        if path.name == "architecture.toml":
            raise PermissionError(13, "Permission denied", str(path))
        return read_text(path, *args, **more)

    monkeypatch.setattr(Path, "read_text", refused)
    status = store.snapshot(entry).status

    # The branch and the uncommitted edit are still shown beside the error.
    assert "cannot read" in status.error and "docs/architecture.toml" in status.error
    assert (status.branch, status.dirty, status.readable) == ("topic", True, False)


def test_a_branch_lookup_that_fails_is_not_answered_from_another_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The checkout is parked on a branch cut before main raised a budget. A
    # lookup of main that fails must not be taken for "there is no main" and
    # answered from where the checkout happens to be.
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]
    git(repo, "branch", "topic")
    declared = "component_cycles = 0"
    raised = mini_architecture(with_store=True).replace(declared, "component_cycles = 3")
    commit_files(repo, {"docs/architecture.toml": raised}, "raise a budget")
    git(repo, "checkout", "-q", "topic")

    away_during_one_call(monkeypatch, gitio, "branch_tip", repo)
    during = store.ledger(entry)
    after = store.ledger(entry)

    assert during is None
    assert after is not None
    assert [(event.key, event.old, event.new) for event in after] == [("component_cycles", 0, 3)]


def test_a_config_that_could_not_be_read_for_one_scan_is_not_kept_as_a_repo_without_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    RepoStore(config).measuring.backfill()
    store, entry = RepoStore(config), config.repos[0]
    read_text, refused = Path.read_text, []

    def refused_once(path: Path, *args: Any, **more: Any) -> str:
        if path.name == "architecture.toml" and not refused:
            refused.append(path)
            raise PermissionError(13, "Permission denied", str(path))
        return read_text(path, *args, **more)

    monkeypatch.setattr(Path, "read_text", refused_once)
    during = store.snapshot(entry)
    after = store.snapshot(entry)

    assert refused and "docs/architecture.toml" in during.status.error
    assert (after.status.error, [budget.key for budget in after.budgets]) == (
        "",
        ["component_cycles"],
    )


@pytest.mark.parametrize("view", ["coupling", "hotspots"])
def test_a_config_that_could_not_be_read_is_not_taken_for_a_repo_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    for n in range(3):  # the api and its store keep changing together
        commit_files(
            repo,
            {"src/mini/api.py": f"A = {n}\n", "src/mini/store.py": f"ROWS = [{n}]\n"},
            f"both {n}",
        )
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]

    away_during_one_call(monkeypatch, archmap, "load_archmap", repo)
    during = getattr(store, view)(entry)
    after = getattr(store, view)(entry)

    assert during == ()
    assert after and after == getattr(RepoStore(config), view)(entry)


def test_a_checkout_gone_for_one_scan_is_not_kept_as_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    RepoStore(config).measuring.backfill()
    store, entry = RepoStore(config), config.repos[0]

    away_during_one_call(monkeypatch, repo_scan, "scan", repo)
    during = store.snapshot(entry)
    after = store.snapshot(entry)

    assert "checkout not found" in during.status.error
    assert (after.status.error, after.metrics is not None) == ("", True)


def test_hotspots_sized_by_a_checkout_that_was_gone_are_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    RepoStore(config).measuring.backfill()
    store, entry = RepoStore(config), config.repos[0]

    away_during_one_call(monkeypatch, repo_scan, "scan", repo)
    during = store.hotspots(entry)
    after = store.hotspots(entry)

    assert during == ()
    assert any(row.sloc for row in after)
    assert after == RepoStore(config).hotspots(entry)


def test_hotspots_of_a_described_commit_use_that_commits_component_map(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    RepoStore(config).measuring.backfill()
    store, entry = RepoStore(config), config.repos[0]
    moved = (
        mini_architecture(with_store=True)
        .replace('Core = ["mini.core"]', "Core = []")
        .replace('Api = ["mini.api", "mini"]', 'Api = ["mini.api", "mini", "mini.core"]')
    )
    commit_files(repo, {"docs/architecture.toml": moved}, "core joins the api")  # not measured

    history = store.findings_history(entry)
    assert history is not None
    described = {row.module: row.component for row in store.hotspots(entry, history)}
    branch = {row.module: row.component for row in store.hotspots(entry)}

    # The findings still describe the commit before the move, and so does this.
    assert (described["mini.core"], branch["mini.core"]) == ("Core", "Api")


@pytest.mark.parametrize(
    ("view", "read_by", "reader"),
    [("hotspots", hotspots, "mine_hotspots"), ("coupling", coupling, "mine_coupling")],
)
def test_a_refresh_forgets_what_is_kept_for_a_described_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str, read_by: object, reader: str
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    RepoStore(config).measuring.backfill()
    store, entry = RepoStore(config), config.repos[0]
    history = store.findings_history(entry)
    assert history is not None
    described = history if view == "hotspots" else history.commits[-1][0]
    real = getattr(read_by, reader)
    asked: list[object] = []

    def counted(*args: object, **more: object) -> object:
        asked.append(args)
        return real(*args, **more)

    first = getattr(store, view)(entry, described)
    monkeypatch.setattr(read_by, reader, counted)
    kept = getattr(store, view)(entry, described)
    store.refresh(entry.name)
    again = getattr(store, view)(entry, described)

    assert kept is first  # kept while nothing is refreshed
    assert len(asked) == 1 and again == first


def test_a_series_that_cannot_be_read_is_asked_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, commits = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    RepoStore(config).measuring.backfill(pre_adoption=True)
    store, entry = RepoStore(config), config.repos[0]

    _away_for_one_call(monkeypatch, history, "mine_measured")
    during = store.history(entry)
    after = store.history(entry)

    assert during == ()
    assert [point.sha for point in after] == list(commits)


def test_a_pre_adoption_pass_borrows_the_config_for_a_head_parked_before_the_kit(
    tmp_path: Path,
) -> None:
    # The checkout's HEAD is on the mainline here, so it is the walk's to
    # measure, with the borrowed config: measured ahead of the walk it was
    # found to predate the kit, and the walk then left it alone as tried.
    repo, (pre_kit, _, grown) = make_measurable_repo(tmp_path)
    git(repo, "checkout", "-q", "--detach", pre_kit)
    config = _config(repo, tmp_path / "cache")

    RepoStore(config).measuring.backfill(pre_adoption=True)

    result = measure.load(config.measure.dir, config.repos[0], pre_kit)
    assert result is not None
    assert (result.status, result.borrowed_config) == ("measured", grown)


def test_a_repo_with_nothing_measured_says_how_much_is_still_to_measure(tmp_path: Path) -> None:
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]

    cold = store.findings_coverage(entry)
    measure.measure(config.measure.dir, entry, grown)
    warm = RepoStore(config).findings_coverage(entry)

    assert (cold.state, cold.pending, cold.provisional()) == ("unmeasured", 3, "")
    assert (warm.state, warm.pending) == ("current", 2)


def test_a_measurement_landing_while_an_answer_is_built_leaves_the_warning_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pass finishes between the answer's two reads. The history read
    # first is the unsettled one, so the count must be at least as old.
    repo, (_, _, grown) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    entry = config.repos[0]
    measure.measure(config.measure.dir, entry, grown)
    store = RepoStore(config)
    build = findings.build_history

    def then_the_pass_finishes(*args: Any, **kwargs: Any) -> findings.FindingHistory | None:
        built = build(*args, **kwargs)
        RepoStore(config).measuring.backfill()  # another process, as the service is to the CLI
        return built

    monkeypatch.setattr(findings, "build_history", then_the_pass_finishes)

    rows, (covered,) = store.fleet_findings(None, 30)

    assert rows == []  # the dependency the tip added still reads as standing here
    assert (covered.pending, covered.complete) == (2, False)
    monkeypatch.setattr(findings, "build_history", build)
    after, (settled,) = RepoStore(config).fleet_findings(None, 30)
    assert [(f.target, f.status) for f in after] == [("Api -> Store", "new")]
    assert settled.complete


@pytest.mark.parametrize("cached", [0, 1, 3])
def test_a_forced_pass_measures_each_commit_once_whatever_is_cached(
    tmp_path: Path, cached: int
) -> None:
    repo, shas = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    for sha in shas[len(shas) - cached :]:  # the newest ones, as a pass leaves them
        measure.measure(config.measure.dir, config.repos[0], sha)
    again: list[str] = []

    count = RepoStore(config).measuring.backfill(
        force=True, on_result=lambda _repo, sha, _outcome: again.append(sha)
    )

    # The rounds of a pass overlap (the newest, the recent, then all): none repeats another.
    assert (count, sorted(again)) == (3, sorted(shas))


# An analyzer that dies on any tree from before the project had its store
# module (a failure of the machine, as the hub reads it: tried again, never
# cached), and is the real one otherwise.
_DIES_BEFORE_THE_STORE = """
import pathlib, runpy, sys
root = pathlib.Path(sys.argv[sys.argv.index("--root") + 1])
if not (root / "src" / "mini" / "store.py").exists():
    sys.exit("analyzer ran out of memory")
runpy.run_path({real!r}, run_name="__main__")
"""


def test_a_commit_that_cannot_be_measured_is_tried_each_pass_and_holds_nothing_provisional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, (_, adopted, grown) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    cache, entry = config.measure.dir, config.repos[0]
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f'[[repos]]\nname = "mini"\npath = "{repo}"\n[measure]\ndir = "{cache}"\n',
        encoding="utf-8",
    )
    new_findings = ["findings", "--config", str(config_file), "--new"]
    real_kit = kit.kit_root()
    broken = tmp_path / "kit" / "scripts" / "measure.py"
    broken.parent.mkdir(parents=True)
    script = _DIES_BEFORE_THE_STORE.format(real=str(real_kit / "scripts" / "measure.py"))
    broken.write_text(script, encoding="utf-8")
    monkeypatch.setattr(measure, "kit_root", lambda: tmp_path / "kit")
    tried: list[tuple[str, str]] = []

    def note(_repo: str, sha: str, outcome: str) -> None:
        tried.append((sha, outcome))

    measure.measure(cache, entry, grown)
    store = RepoStore(config)
    assert store.findings_coverage(entry).pending == 2  # no pass has been through yet
    assert main(new_findings) == 3

    assert store.measuring.backfill(on_result=note) == 2

    # Tried once, though all three rounds of the pass cover it, and not cached as a verdict.
    assert [t for t in tried if t[0] == adopted] == [(adopted, "analyzer ran out of memory")]
    assert measure.load(cache, entry, adopted) is None
    # The pass has been everywhere, so nothing is still to come: here, and in
    # a process that never ran a pass (the findings command).
    covered = store.findings_coverage(entry)
    assert (covered.state, covered.pending, covered.provisional()) == ("current", 0, "")
    assert main(new_findings) == 0
    # Every later pass tries it again...
    assert store.measuring.backfill(on_result=note) == 1
    assert tried[-1] == (adopted, "analyzer ran out of memory")
    # ...and the day it works, it is an ordinary measured commit.
    monkeypatch.setattr(measure, "kit_root", lambda: real_kit)
    assert store.measuring.backfill(on_result=note) == 1
    assert tried[-1] == (adopted, "measured")
    files = measure.cache_file(cache, entry, adopted).parent.iterdir()
    assert {path.name.split(".", 1)[1] for path in files} == {"json.gz"}


def test_a_refresh_during_a_pass_has_its_new_commit_measured_before_more_history(
    tmp_path: Path,
) -> None:
    config, shas = _fleet(tmp_path)
    first = config.repos[0]
    store = RepoStore(config)
    landed: list[tuple[str, str]] = []

    def fetch_during_the_second(repo: str, sha: str, _outcome: str) -> None:
        landed.append((repo, sha))
        if len(landed) == 2:  # the pass is in b: a refresh brings a its next commit
            commit_files(first.path, {"src/mini/more.py": "MORE = 1\n"}, "more")
            assert store.measuring.backfill() == 0

    count = store.measuring.backfill(on_result=fetch_during_the_second)

    newest = git(first.path, "rev-parse", "HEAD").strip()
    # The pass gave way after the repo it was in and began again at the newest
    # commits. Had it not, c's newest and then a's history would come first.
    assert landed[:4] == [
        ("a", shas["a"][-1]),
        ("b", shas["b"][-1]),
        ("a", newest),
        ("c", shas["c"][-1]),
    ]
    assert count == 10 and len(set(landed)) == 10  # everything, each commit once
