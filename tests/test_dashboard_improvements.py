"""Overview card summaries, the repo findings table, the revision picker, and the
``findings`` CLI, over a hub-measured fixture repo."""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.conftest import commit_files, git, make_measurable_repo

from guardrail_hub import gitio
from guardrail_hub.cli import main
from guardrail_hub.config import HubConfig, MeasureConfig, ServerConfig
from guardrail_hub.models import MainlineCommit, RepoEntry
from guardrail_hub.store import RepoStore
from guardrail_hub.web import create_app

BRANCHY = (
    "def route(x: int) -> int:\n"
    + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(11))
    + "    return -1\n"
)


@dataclass(frozen=True)
class World:
    config: HubConfig
    store: RepoStore
    client: TestClient
    repo: Path
    route_sha: str


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> World:
    root = tmp_path_factory.mktemp("dashboard")
    repo, _ = make_measurable_repo(root)
    commit_files(repo, {"src/mini/core.py": BRANCHY}, "Add a router (#7)")
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=root / "cache"),
    )
    store = RepoStore(config)
    store.backfill()
    store.warm_findings()
    client = TestClient(create_app(config, lambda config: store))
    return World(config, store, client, repo, git(repo, "rev-parse", "HEAD").strip())


def test_pr_references_from_squash_and_merge_subjects() -> None:
    def pr(subject: str) -> str:
        return MainlineCommit("a" * 40, "2026-12-20", subject).pr

    assert pr("Attention page and Lithos task creation (#10)") == "#10"
    assert pr("Merge pull request #45 from agent-lore/feature") == "#45"
    assert pr("fix: no pull request here") == ""


def test_mainline_subjects_are_newest_first(world: World) -> None:
    rows = gitio.mainline_subjects(world.repo, "main", 2)

    assert [subject for _, _, subject in rows] == ["Add a router (#7)", "add a store"]
    assert rows[0][0] == world.route_sha


def test_a_pull_request_number_names_its_commit(world: World) -> None:
    entry = world.config.repos[0]

    assert world.store.resolve_ref(entry, "#7") == world.route_sha
    assert world.store.resolve_ref(entry, "#99") == "#99"  # unknown: left for git to refuse
    assert world.store.comparison(entry, "", "#7")["head"] == world.route_sha


def test_overview_card_counts_new_findings_and_shows_the_gates(world: World) -> None:
    page = world.client.get("/").text

    # the router and the Api -> Store dependency both arrived inside the window
    assert "2 new" in page and "0 worse" in page and "in 30 days" in page
    assert 'class="gate gate-off">new<' in page  # the fixture enables no gate


def test_repo_page_ranks_findings_with_status_since_and_trend(world: World) -> None:
    page = world.client.get("/repos/mini").text

    assert 'id="findings"' in page
    assert "<code>mini.core.route</code>" in page
    assert "function complexity" in page
    assert world.route_sha[:7] in page
    assert 'class="spark"' in page
    # nothing recorded: one line instead of two empty evidence rows
    assert "No branch-coverage or mutation evidence is recorded" in page
    assert "Mutation testing" not in page


def test_findings_table_sorts_and_groups_from_the_url(world: World) -> None:
    by_name = world.client.get("/repos/mini?sort=name&group=module").text

    assert 'class="active" href="?sort=name&amp;group=module#findings">name<' in by_name
    assert '<tr class="group-row"><th colspan="8"><code>mini.core</code>' in by_name


def test_revision_picker_lists_pull_requests_and_accepts_one(world: World) -> None:
    page = world.client.get("/repos/mini/changes?head=%237").text

    assert f'<option value="{world.route_sha}">#7 Add a router (#7)' in page
    assert "Head: #7 Add a router (#7)" in page
    assert "pull request number such as" in page


def _cli(world: World, tmp_path: Path, *args: str) -> list[str]:
    config = tmp_path / "config.toml"
    config.write_text(
        f'[[repos]]\nname = "mini"\npath = "{world.repo}"\n'
        + f'[measure]\ndir = "{world.config.measure.dir}"\n',
        encoding="utf-8",
    )
    return ["findings", "--config", str(config), *args]


def test_cli_lists_ranked_findings_as_text_and_json(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(_cli(world, tmp_path)) == 0
    text = capsys.readouterr().out
    assert "new" in text and "mini.core.route" in text and "12/10" in text

    assert main(_cli(world, tmp_path, "--new", "--since", "7d", "--json")) == 0
    rows = {row["target"]: row for row in json.loads(capsys.readouterr().out)}
    assert set(rows) == {"mini.core.route", "Api -> Store"}
    row = rows["mini.core.route"]
    assert (row["status"], row["value"], row["threshold"]) == ("new", 12, 10)
    assert row["since_date"] == datetime.date.today().isoformat()


def test_cli_rejects_a_bad_window_and_an_unknown_repo(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        main(_cli(world, tmp_path, "--since", "a month"))
    assert main(_cli(world, tmp_path, "--repo", "nope")) == 1
    assert "not in the registry" in capsys.readouterr().err


def test_summary_flags_an_invalid_policy_and_an_unmeasured_newest_commit() -> None:
    from guardrail_hub.findings import build_history, summarize
    from guardrail_hub.review import engine

    review = engine().policy_config({"review": {}})
    review["limits"] = {**review["limits"], "function_length": "75"}
    bad = {"functions": {}, "modules": {}, "graph": {"edges": []}, "review": review}
    today = datetime.date(2026, 12, 20)
    shas = [("a" * 40, today), ("b" * 40, today)]

    history = build_history("r", shas, {"a" * 40: bad}.get)

    assert history is not None
    summary = summarize(history, today)
    assert "Invalid threshold" in summary.error and not summary.current
