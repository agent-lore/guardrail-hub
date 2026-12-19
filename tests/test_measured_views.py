"""The dashboard's views over hub-measured commits — no committed snapshot anywhere.

One module-scoped world: the tiny project from ``make_measurable_repo`` and a
``RepoStore`` with ``[measure]`` on. The world is measured once (the real
analyzer); tests that need a not-yet-measured state build their own store.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.conftest import commit_snapshot, git, make_measurable_repo, make_metrics

from guardrail_hub import measure, repo_scan, review
from guardrail_hub.cli import main
from guardrail_hub.config import HubConfig, MeasureConfig, ServerConfig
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
    count = store.backfill()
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


def test_unmeasured_repo_renders_a_not_yet_badge_then_fills_in(tmp_path: Path) -> None:
    repo, (_, adopted, grown) = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]

    before = store.snapshot(entry)
    assert not before.has_metrics
    assert "not measured yet" in before.status.error
    assert store.history(entry) == ()

    outcomes: list[tuple[str, str, str]] = []
    store.backfill("mini", on_result=lambda *row: outcomes.append(row))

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

    assert store.backfill() == 0
    assert store.measurement(config.repos[0], "a" * 40) is None
    assert "no metrics.json" in store.snapshot(config.repos[0]).status.error


def test_stopped_store_starts_no_measuring(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    store = RepoStore(_config(repo, tmp_path / "cache"))

    store.stop()

    assert store.backfill() == 0


def test_head_parked_on_a_feature_branch_is_measured_too(tmp_path: Path) -> None:
    repo, (_, adopted, grown) = make_measurable_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "feature")
    git(repo, "commit", "-q", "--allow-empty", "-m", "work in progress", "--no-verify")
    feature_head = git(repo, "rev-parse", "HEAD").strip()
    config = _config(repo, tmp_path / "cache")
    store, entry = RepoStore(config), config.repos[0]

    store.backfill()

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
            nested.extend(store.backfill() for _ in range(3))
        return 0

    monkeypatch.setattr(measure, "backfill", fake_backfill)
    monkeypatch.setattr(measure, "load", lambda *args: Measurement(sha="x", status="measured"))

    store.backfill()

    assert nested == [0, 0, 0]  # none of them waited or ran its own pass
    assert len(rounds) == 2  # the running pass went round once more, not three times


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

    assert result == {"sha": grown, "metrics": {"schema": 1}}


def test_startup_and_refresh_measure_in_the_background(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = _config(repo, tmp_path / "cache")
    started: list[str | None] = []
    twice = threading.Event()

    class RecordingStore(RepoStore):
        def backfill(self, name: str | None = None, **kwargs: object) -> int:
            started.append(name)
            if len(started) == 2:
                twice.set()
            return 0

    with TestClient(create_app(config, RecordingStore)) as client:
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
