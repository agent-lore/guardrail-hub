"""Overview card summaries, the repo findings table, the revision picker, and the
``findings`` CLI, over a hub-measured fixture repo."""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.conftest import (
    commit_files,
    git,
    make_measurable_repo,
    make_metrics,
    make_monorepo,
    make_repo,
)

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
    store.measuring.backfill()
    store.warm_findings()
    client = TestClient(create_app(config, lambda config: store))
    return World(config, store, client, repo, git(repo, "rev-parse", "HEAD").strip())


def test_pr_references_from_squash_and_merge_subjects() -> None:
    def pr(subject: str) -> str:
        return MainlineCommit("a" * 40, "2026-12-20", subject).pr

    assert pr("Attention page and Lithos task creation (#10)") == "#10"
    assert pr("Merge pull request #45 from agent-lore/feature") == "#45"
    assert pr("fix: no pull request here") == ""
    # the squash suffix names the PR, not a reference earlier in the title
    assert pr("Follow up on router (#7) with docs (#8)") == "#8"
    assert pr("Follow up on router (#7) with docs") == ""
    assert pr('Revert "Merge pull request #45 from agent-lore/feature"') == ""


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
    assert '<tr class="group-row"><th colspan="9"><code>mini.core</code>' in by_name


def test_revision_picker_lists_pull_requests_and_accepts_one(world: World) -> None:
    page = world.client.get("/repos/mini/changes?head=%237").text

    assert f'<option value="{world.route_sha}">#7 Add a router (#7)' in page
    assert f"with head <code>{world.route_sha[:12]}</code> #7 Add a router (#7)" in page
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
    document = json.loads(capsys.readouterr().out)
    assert document["complete"] is True
    assert [(r["repo"], r["state"]) for r in document["repos"]] == [("mini", "current")]
    # The fields a consumer may rely on, and nothing the hub keeps for itself.
    public = {"repo", "state", "measured", "measured_date", "head", "error", "note"}
    assert set(document["repos"][0]) == public
    rows = {row["target"]: row for row in document["findings"]}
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


def test_an_older_pull_request_is_found_beyond_the_pickers_commits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = world.config.repos[0]
    monkeypatch.setattr(world.store, "mainline_commits", lambda entry: ())  # past the 200 shown

    assert world.store.resolve_ref(entry, "#7") == world.route_sha
    assert world.store.resolve_ref(entry, "#99") == "#99"


def test_revision_form_leaves_an_implicit_base_blank_and_keeps_a_chosen_one(
    world: World,
) -> None:
    implicit = world.client.get("/repos/mini/changes?head=%237").text

    assert '<input name="base" list="commits" value="" placeholder=' in implicit
    assert "required" not in implicit
    assert "(chosen for you)" in implicit
    assert world.route_sha[:12] in implicit  # the resolved head, shown beside the form

    parent = git(world.repo, "rev-parse", f"{world.route_sha}^").strip()
    chosen = world.client.get(f"/repos/mini/changes?base={parent}&head=%237").text
    assert f'<input name="base" list="commits" value="{parent}"' in chosen
    assert "(chosen for you)" not in chosen


def _monorepo_world(root: Path) -> tuple[RepoStore, RepoEntry]:
    repo, _ = make_measurable_repo(root, subdir="server")
    commit_files(repo, {"server/src/mini/core.py": BRANCHY}, "Add a router (#7)")
    commit_files(repo, {"ui/app.js": "export const x = 1;\n"}, "Restyle the client (#8)")
    entry = RepoEntry(name="mono-server", path=repo, family="test", subdir="server")
    config = HubConfig(
        repos=(entry,),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=root / "cache"),
    )
    store = RepoStore(config)
    store.measuring.backfill()
    return store, entry


def test_a_pull_request_that_skips_a_monorepo_project_inherits_nothing(tmp_path: Path) -> None:
    store, entry = _monorepo_world(tmp_path)

    skipped = store.comparison(entry, "", "#8")
    assert skipped["error"] == ""
    assert not [r for r in skipped["violations"] if r["status"] in ("new", "worsened")]
    assert any("did not change server/" in w for w in skipped["warnings"])

    router = store.comparison(entry, "", "#7")
    assert ("mini.core.route", "new") in {(r["target"], r["status"]) for r in router["violations"]}
    assert not any("did not change" in w for w in router["warnings"])


def _stale_world(root: Path, *, measured: bool) -> tuple[Path, Path]:
    repo, _ = make_measurable_repo(root)
    commit_files(repo, {"src/mini/core.py": BRANCHY}, "Add a router (#7)")
    cache = root / "cache"
    if measured:
        config = HubConfig(
            repos=(RepoEntry(name="mini", path=repo, family="test"),),
            server=ServerConfig(),
            measure=MeasureConfig(enabled=True, dir=cache),
        )
        RepoStore(config).measuring.backfill()
        # fixed, but not measured yet
        commit_files(repo, {"src/mini/core.py": "def route(x: int) -> int:\n    return x\n"}, "fix")
    path = root / "config.toml"
    path.write_text(
        f'[[repos]]\nname = "mini"\npath = "{repo}"\n[measure]\ndir = "{cache}"\n',
        encoding="utf-8",
    )
    return repo, path


def test_cli_says_when_findings_are_behind_the_newest_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, config = _stale_world(tmp_path, measured=True)
    head = git(repo, "rev-parse", "HEAD").strip()

    assert main(["findings", "--config", str(config), "--repo", "mini", "--json"]) == 3
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["complete"] is False
    (state,) = document["repos"]
    assert (state["state"], state["head"]) == ("behind", head)
    assert state["measured"] == git(repo, "rev-parse", "HEAD^").strip()
    assert f"the newest commit {head[:12]} is not measured yet" in captured.err


def test_cli_never_reports_an_unmeasured_repo_as_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, config = _stale_world(tmp_path, measured=False)

    assert main(["findings", "--config", str(config)]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "mini: no hub measurement yet" in captured.err


def test_coverage_names_an_invalid_policy() -> None:
    from guardrail_hub.findings import FindingHistory, coverage

    day = datetime.date(2026, 12, 20)
    history = FindingHistory("r", (("a" * 40, day),), {}, {}, error="Invalid threshold")

    found = coverage("r", history)
    assert (found.state, found.complete) == ("invalid", False)
    assert "Invalid threshold" in found.describe()


def test_repo_page_names_the_measured_commit_when_behind(tmp_path: Path) -> None:
    repo, _ = _stale_world(tmp_path, measured=True)
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    store = RepoStore(config)
    page = TestClient(create_app(config, lambda config: store)).get("/repos/mini").text

    measured = git(repo, "rev-parse", "HEAD^").strip()
    head = git(repo, "rev-parse", "HEAD").strip()
    assert "These findings describe <a href=" in page
    assert f"<code>{measured[:12]}</code></a>" in page
    assert f"The newest commit, <code>{head[:12]}</code>, is not measured yet" in page


def test_overview_gates_read_todays_toml_for_a_committed_snapshot(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    toml = repo / "docs" / "architecture.toml"
    toml.write_text(toml.read_text() + "\n[review]\nenforce_new = true\n", encoding="utf-8")
    commit_files(repo, {}, "enforce new findings")
    config = HubConfig(
        repos=(RepoEntry(name="fixture", path=repo, family="test"),), server=ServerConfig()
    )

    page = TestClient(create_app(config)).get("/").text

    assert 'class="gate gate-on">new<' in page
    assert 'class="gate gate-off">worse<' in page


def test_findings_table_keeps_the_policy_and_the_exceptions_reason(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    exception = (
        'metric = "function_complexity"\ntarget = "mini.core.route"\nlimit = 13\n'
        + 'reason = "One flat dispatch table reads best."\n'
        + 'review = "revisit when a case grows logic"\n'
    )
    commit_files(
        repo,
        {"src/mini/core.py": BRANCHY, "docs/architecture-exceptions/route.toml": exception},
        "Add a router (#7)",
    )
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    store = RepoStore(config)
    store.measuring.backfill()

    page = TestClient(create_app(config, lambda config: store)).get("/repos/mini").text

    assert "<th>Policy</th>" in page and "<td>review</td>" in page
    assert (
        '<details class="decision"><summary><span class="state state-accepted">accepted to 13'
        in page
    )
    assert "One flat dispatch table reads best." in page
    assert "Review: revisit when a case grows logic" in page


def test_a_feature_branch_checkout_keeps_its_own_violations(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "feature")
    commit_files(repo, {"src/mini/core.py": BRANCHY}, "Add a router")
    feature = git(repo, "rev-parse", "HEAD").strip()
    main_tip = git(repo, "rev-parse", "main").strip()
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    store = RepoStore(config)
    store.measuring.backfill()

    page = TestClient(create_app(config, lambda config: store)).get("/repos/mini").text

    # the checkout's own table, from its own measurement, holds the branch-only violation
    assert "<tr><td><code>mini.core.route</code></td><td>function_complexity</td>" in page
    # the default branch's ranking follows, labelled with its branch and commit
    assert "Ranked findings on main" in page
    assert f"This checkout is at <code>{feature[:12]}</code>, not the tip of main" in page
    assert f"main's history at <code>{main_tip[:12]}</code>" in page


def test_a_chosen_head_compares_with_its_parent_from_committed_snapshots(tmp_path: Path) -> None:
    repo = make_monorepo(
        tmp_path, "server", [make_metrics(), make_metrics(graph={"cross_component_edges": 9})]
    )
    commit_files(repo, {"ui/app.js": "export const x = 1;\n"}, "Restyle the client (#8)")
    entry = RepoEntry(name="mono-server", path=repo, family="test", subdir="server")
    store = RepoStore(HubConfig(repos=(entry,), server=ServerConfig()))
    parent = git(repo, "rev-parse", "HEAD^").strip()

    chosen = store.comparison(entry, "", "#8")
    assert (chosen["error"], chosen["base"]) == ("", parent)
    assert any("did not change server/" in w for w in chosen["warnings"])

    # the default view still opens on the project's last snapshot change
    assert store.comparison(entry, "", "")["base"] == git(repo, "rev-parse", "HEAD~2").strip()


def test_an_unreadable_parent_says_to_choose_a_base(tmp_path: Path) -> None:
    repo, (_, adopted, _) = make_measurable_repo(tmp_path)  # no committed snapshots at all
    entry = RepoEntry(name="mini", path=repo, family="test")
    store = RepoStore(HubConfig(repos=(entry,), server=ServerConfig()))

    error = store.comparison(entry, "", adopted)["error"]

    assert f"the commit before {adopted}" in error and "choose a base" in error
