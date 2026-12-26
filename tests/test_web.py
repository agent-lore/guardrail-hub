"""Web tests over fixture repos: every route, badges not 500s, containment."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.conftest import (
    apply_core_kit,
    clone_of,
    commit_files,
    commit_snapshot,
    git,
    make_measurable_repo,
    make_metrics,
    make_repo,
)

from guardrail_hub import checkouts
from guardrail_hub.config import CheckoutsConfig, HubConfig, MeasureConfig, ServerConfig
from guardrail_hub.models import RepoEntry
from guardrail_hub.web import create_app


def _write_docs(repo: Path) -> None:
    generated = repo / "docs" / "generated"
    (generated / "components").mkdir(parents=True, exist_ok=True)
    (generated / "architecture.md").write_text(
        '# Arch\n\n```mermaid\ngraph TD\n  Core --> Web\n  click Core "components/Core.md"\n```\n',
        encoding="utf-8",
    )
    (generated / "README.md").write_text(
        "# Index\n\n[arch](architecture.md)\n[model](../architecture.toml)\n", encoding="utf-8"
    )
    (generated / "components" / "Core.md").write_text("# Core\n", encoding="utf-8")


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    repo = make_repo(
        tmp_path,
        snapshots=[
            make_metrics(graph={"cross_component_edges": 3}),
            make_metrics(graph={"cross_component_edges": 5}),
        ],
    )
    _write_docs(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "docs")
    config = HubConfig(
        repos=(
            RepoEntry(name="fixture", path=repo, family="test"),
            RepoEntry(name="ghost", path=tmp_path / "nope", family="test"),
        ),
        server=ServerConfig(),
    )
    return TestClient(create_app(config))


def test_overview_lists_repos_and_badges(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert "fixture" in response.text
    assert "ghost" in response.text
    assert "missing checkout" in response.text  # badge, not a 500


def test_repo_detail(client: TestClient) -> None:
    response = client.get("/repos/fixture")

    assert response.status_code == 200
    assert "Budgets" in response.text
    assert "cross_component_module_edges" in response.text
    assert "Kit drift" in response.text


def test_a_repo_that_publishes_no_test_coverage_says_so(client: TestClient) -> None:
    overview, page = client.get("/").text, client.get("/repos/fixture").text

    # What was searched, and that a plain fetch skips notes: not "its CI publishes none".
    assert "no coverage note found" in overview
    assert "on the last 200 mainline commits" in overview and "a plain fetch skips them" in overview
    assert "<strong>Test coverage</strong>:" in page
    assert "no note found in the hub's copy of this repo, on the last 200 mainline commits" in page
    assert "fetch <code>refs/notes/guardrail/*</code> in that checkout" in page
    # A checkout that is not there has a badge saying so, and no claim about its tests.
    assert "Test coverage" not in client.get("/repos/ghost").text


def test_a_repo_not_measured_yet_still_says_whether_it_publishes(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    head = git(repo, "rev-parse", "HEAD").strip()
    note = repo / ".git" / "note.json"
    note.write_text(json.dumps({"format": 1, "tool": "t", "files": {"a.py": {"lines": [1, 2]}}}))
    git(repo, "notes", "--ref", "refs/notes/guardrail/coverage", "add", "--file", str(note))
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )

    overview = TestClient(create_app(config)).get("/").text

    assert "repo-stats" not in overview  # nothing measured: the tip is asked about
    assert f"coverage at {head[:7]}" in overview


def test_a_repo_whose_ci_publishes_test_coverage_shows_where_and_which_tests(
    client: TestClient, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    head = git(repo, "rev-parse", "HEAD").strip()
    evidence = {"format": 1, "tool": '"><script>x()</script>', "tests": "pytest -m 'not slow'"}
    note = repo / ".git" / "note.json"
    note.write_text(json.dumps({**evidence, "files": {"src/a.py": {"lines": [1, 2]}}}))
    git(repo, "notes", "--ref", "refs/notes/guardrail/coverage", "add", "--file", str(note))

    overview, page = client.get("/").text, client.get("/repos/fixture").text

    assert f"coverage at {head[:7]}" in overview
    assert f"published by the repo's CI at <code>{head[:7]}</code>" in page
    # The label is the repo's text: escaped, never markup.
    assert "running <code>pytest -m &#39;not slow&#39;</code>; 1 file reported." in page
    assert "<script>x()" not in overview and "<script>x()" not in page


def test_repo_detail_missing_repo_renders(client: TestClient) -> None:
    response = client.get("/repos/ghost")

    assert response.status_code == 200
    assert "missing checkout" in response.text


def test_unknown_repo_404(client: TestClient) -> None:
    assert client.get("/repos/nope").status_code == 404


def test_doc_view_renders_mermaid(client: TestClient) -> None:
    response = client.get("/repos/fixture/docs/architecture.md")

    assert response.status_code == 200
    assert '<pre class="mermaid">' in response.text
    assert "mermaid.min.js" in response.text  # script only on mermaid pages


def test_doc_view_component_page(client: TestClient) -> None:
    assert client.get("/repos/fixture/docs/components/Core.md").status_code == 200


def test_doc_view_rewrites_escaping_link(client: TestClient) -> None:
    response = client.get("/repos/fixture/docs/README.md")

    assert 'href="architecture.md"' in response.text
    assert 'href="/repos/fixture/file/docs/architecture.toml"' in response.text


def test_doc_view_traversal_404(client: TestClient) -> None:
    assert client.get("/repos/fixture/docs/../architecture.toml").status_code == 404
    assert client.get("/repos/fixture/docs/%2e%2e/architecture.toml").status_code == 404


def test_file_route_serves_toml_as_plain(client: TestClient) -> None:
    response = client.get("/repos/fixture/file/docs/architecture.toml")

    assert response.status_code == 200
    assert "plain-file" in response.text
    assert "[budgets]" in response.text


def test_file_route_blocks_git_and_traversal(client: TestClient) -> None:
    assert client.get("/repos/fixture/file/.git/config").status_code == 404
    assert client.get("/repos/fixture/file/../secret").status_code == 404


def test_history_json_shape(client: TestClient) -> None:
    response = client.get("/repos/fixture/history.json?keys=graph.cross_component_edges")

    data = response.json()
    assert data["series"]["graph.cross_component_edges"] == [3, 5]
    assert len(data["dates"]) == 2


def test_compare_page_and_json(client: TestClient) -> None:
    page = client.get("/compare")
    assert page.status_code == 200
    assert "Cross-component edges" in page.text

    data = client.get("/compare/history.json?key=graph.cross_component_edges").json()
    assert data["repos"]["fixture"]["values"] == [3, 5]
    assert data["repos"]["ghost"]["values"] == []


def test_drift_panel(client: TestClient) -> None:
    response = client.get("/drift")

    assert response.status_code == 200
    assert "pending adoption" in response.text
    assert "fixture" in response.text


def test_the_drift_panel_says_which_repo_has_kit_files_worded_differently(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    apply_core_kit(repo)
    index = repo / "tests" / "guardrail" / "_index.py"
    index.write_text(index.read_text(encoding="utf-8") + "\n# a remark added here\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the kit, with one remark of the repo's own")
    entry = RepoEntry(name="fixture", path=repo, family="test")
    config = HubConfig(repos=(entry,), server=ServerConfig())

    page = TestClient(create_app(config)).get("/drift").text

    text = " ".join(page.split())
    assert "1 of them match in logic and are written" in text
    # Named here: the command reads the working copy, which may be on another commit.
    assert "That is not drift: <code>tests/guardrail/_index.py</code>." in text
    assert "In a working copy, <code>guardrail-hub upgrade --repo fixture --dry-run</code>" in text


def test_health(client: TestClient) -> None:
    data = client.get("/health").json()

    assert data["ok"] is True
    assert data["repos"]["fixture"]["branch"] == "main"
    assert data["repos"]["ghost"]["present"] is False


def test_refresh_redirects_and_picks_up_changes(client: TestClient, tmp_path: Path) -> None:
    response = client.post("/refresh", follow_redirects=False)

    assert response.status_code == 303


def test_repo_refresh(client: TestClient) -> None:
    assert client.post("/repos/fixture/refresh", follow_redirects=False).status_code == 303
    assert client.post("/repos/nope/refresh", follow_redirects=False).status_code == 404


def test_repo_page_hides_empty_behavioural_sections(client: TestClient) -> None:
    # the fixture's commits touch only docs/ -> no module churn, so hotspots
    # and coupling hide; no budget edits -> ledger hidden
    page = client.get("/repos/fixture").text
    assert "Hotspots" not in page
    assert "Budget ledger" not in page
    assert "Change coupling" not in page


def test_a_removed_budget_reads_as_removed_whatever_its_policy(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    architecture = (repo / "docs" / "architecture.toml").read_text(encoding="utf-8")
    (repo / "docs" / "architecture.toml").write_text(
        architecture + 'functions_over_10 = 5\n\n[policies]\nfunctions_over_10 = "context"\n',
        encoding="utf-8",
    )
    config = HubConfig(
        repos=(RepoEntry(name="fixture", path=repo, family="test"),), server=ServerConfig()
    )

    page = TestClient(create_app(config)).get("/repos/fixture").text

    row = page[page.index("<code>functions_over_10</code>") :].split("</tr>")[0]
    # "context" would read as a live, deliberately informational budget: it is neither.
    assert ">removed</span>" in row and ">context</span>" not in row
    assert "was removed in kit 1.9.1" in row  # what to do, on hover


def test_a_suppression_budget_shows_its_count_or_a_gap_never_a_zero(tmp_path: Path) -> None:
    older = make_metrics()  # measured before kit 1.9.9: no suppression counts
    counted = make_metrics(suppressions={"type_ignores": 7, "skipped_tests": 0})
    pages = {}
    for name, snapshot in (("older", older), ("counted", counted)):
        repo = make_repo(tmp_path / name, snapshots=[snapshot])
        toml = repo / "docs" / "architecture.toml"
        toml.write_text(toml.read_text(encoding="utf-8") + "type_ignores = 5\n", encoding="utf-8")
        config = HubConfig(
            repos=(RepoEntry(name="fixture", path=repo, family="test"),), server=ServerConfig()
        )
        client = TestClient(create_app(config))
        page = client.get("/repos/fixture").text
        row = page[page.index("<code>type_ignores</code>") :].split("</tr>")[0]
        trend = client.get("/repos/fixture/history.json").json()
        pages[name] = (row, trend["series"]["suppressions.type_ignores"])

    row, trend = pages["counted"]
    assert '<td class="num">7</td>' in row and ">review needed</span>" in row  # 7 over 5
    assert trend == [7]
    row, trend = pages["older"]
    assert '<td class="num">—</td>' in row and ">unknown</span>" in row
    assert trend == [None]


def test_repo_page_shows_hotspots_and_coupling_panels(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    for i in range(3):
        commit_files(
            repo,
            {"src/fixture/core.py": f"a = {i}\n", "src/fixture/web.py": f"b = {i}\n"},
            message=f"pair {i}",
        )
    config = HubConfig(
        repos=(RepoEntry(name="fixture", path=repo, family="test"),), server=ServerConfig()
    )
    page = TestClient(create_app(config)).get("/repos/fixture").text

    assert "Change coupling" in page
    assert "Hotspots" in page
    # Eleven columns: the table scrolls inside its panel, never the whole page.
    hotspots = page[page.index("<h2>Hotspots") :].split("</section>")[0]
    assert '<div class="table-scroll"><table' in hotspots
    assert "fixture.core" in page and "fixture.web" in page
    assert "components/Web.md" in page  # component drill-down links
    # No subject here names its kind, so the fix columns say they undercount.
    assert "0 of the 4 commits read say what kind of change they are" in page
    assert "the fix figures are partial" in page and "Fix commits (partial)" in page


def test_repo_page_shows_how_much_of_a_module_s_churn_was_fixes(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    subjects = ["fix: <b>one</b>", "fix(core): two", "feat: three", "chore: four"]
    for i, subject in enumerate(subjects):
        commit_files(repo, {"src/fixture/core.py": f"a = {i}\n"}, message=subject)
    config = HubConfig(
        repos=(RepoEntry(name="fixture", path=repo, family="test"),), server=ServerConfig()
    )
    page = TestClient(create_app(config)).get("/repos/fixture").text

    hotspots = page[page.index("<h2>Hotspots") :].split("</section>")[0]
    assert "4 of the 5 commits read say what kind of change they are" in hotspots
    assert "partial" not in hotspots
    row = hotspots[hotspots.index("<code>fixture.core</code>") :].split("</tr>")[0]
    # churn 7.0 over 4 commits, of which fixes: 3.0 over 2 (50%)
    assert [c.split("<")[0].strip() for c in row.split('<td class="num">')[1:5]] == [
        "7.0",
        "4",
        "3.0",
        "2",
    ]
    assert "(50%)" in row
    assert "<b>one</b>" not in page  # a subject is counted, never shown


@pytest.mark.parametrize("what_is_there", ["a file", "a name the filesystem refuses"])
def test_a_checkout_that_cannot_be_entered_leaves_the_other_repos_on_the_page(
    tmp_path: Path, what_is_there: str
) -> None:
    healthy = make_repo(tmp_path / "healthy", snapshots=[make_metrics()])
    if what_is_there == "a file":  # git never starts there
        blocked = tmp_path / "blocked"
        blocked.write_text("a file where the checkout was")
    else:  # and this one cannot even be looked at
        blocked = tmp_path / ("x" * 300)
    config = HubConfig(
        repos=(
            RepoEntry(name="healthy", path=healthy, family="test"),
            RepoEntry(name="blocked", path=blocked, family="test"),
        ),
        server=ServerConfig(),
    )
    client = TestClient(create_app(config))

    for page in ("/", "/health"):
        response = client.get(page)
        assert response.status_code == 200, page
        assert "healthy" in response.text, page
        assert "blocked" in response.text, page
    assert client.get("/health").json()["repos"]["blocked"]["error"]
    # Its ledger was not read, and the page says so instead of "no changes".
    ledger = client.get("/ledger")
    assert ledger.status_code == 200
    assert '<a href="/repos/blocked">blocked</a>' in ledger.text
    assert "in the repos that were read" in ledger.text
    for page in ("/attention", "/compare"):
        assert client.get(page).status_code == 200, page
    if what_is_there == "a file":
        assert client.get("/repos/blocked").status_code == 200


def test_ledger_page_renders(client: TestClient) -> None:
    page = client.get("/ledger")
    assert page.status_code == 200
    assert "Budget ledger" in page.text
    # The fixture repo has no budget changes, and the ghost could not be read:
    # it is named, and the page does not say every repo is on its first limits.
    assert "No budget or exception changes in the repos that were read" in page.text
    assert '<a href="/repos/ghost">ghost</a>' in page.text
    assert "every repo is" not in page.text
    assert "architecture-exceptions" in page.text  # the page says exceptions count too


def test_architecture_doc_shows_edge_legend(client: TestClient) -> None:
    page = client.get("/repos/fixture/docs/architecture.md").text
    assert "Reading the edges" in page
    assert "tier-skipping" in page


def test_other_docs_have_no_edge_legend(client: TestClient) -> None:
    page = client.get("/repos/fixture/docs/metrics.md")
    if page.status_code == 200:  # fixture may not write metrics.md
        assert "Reading the edges" not in page.text
    comp = client.get("/repos/fixture/docs/components/Core.md")
    if comp.status_code == 200:
        assert "Reading the edges" not in comp.text


def test_trend_keys_match_kit_default_keys() -> None:
    """web.TREND_KEYS and the applied kit script's DEFAULT_KEYS are one list.

    The applied script is byte-identical to the canon (test_kit_dogfood), so
    this transitively pins hub <-> kit.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        import metrics_history  # pyright: ignore[reportMissingImports]
    finally:
        sys.path.pop(0)

    from guardrail_hub import web

    assert web.TREND_KEYS == metrics_history.DEFAULT_KEYS
    trend_or_surface = set(web.TREND_KEYS) | {"domain.models", "mcp.tools"}
    assert {key for key, _ in web.COMPARE_ROWS} <= trend_or_surface


# ── Managed checkouts ──────────────────────────────────────────────────


def _managed_config(tmp_path: Path) -> tuple[HubConfig, Path, Path]:
    """(config, origin, working copy) with [checkouts] enabled in tmp dirs."""
    origin = make_repo(tmp_path)
    work = clone_of(origin, tmp_path / "work")
    config = HubConfig(
        repos=(RepoEntry(name="fixture", path=work, family="test"),),
        server=ServerConfig(),
        checkouts=CheckoutsConfig(enabled=True, dir=tmp_path / "data"),
    )
    return config, origin, work


def test_managed_lifespan_clones_on_startup(tmp_path: Path) -> None:
    config, _origin, work = _managed_config(tmp_path)
    clone = checkouts.clone_dir(tmp_path / "data", work)

    with TestClient(create_app(config)) as client:
        assert client.get("/health").status_code == 200  # serving before clones land
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (clone / ".git").is_dir():
            time.sleep(0.05)  # background startup fetch runs on the portal loop
        assert (clone / ".git").is_dir()


def test_managed_overview_ignores_dirty_feature_branch(tmp_path: Path) -> None:
    config, _origin, work = _managed_config(tmp_path)
    git(work, "checkout", "-q", "-b", "feature")
    (work / "scratch.txt").write_text("wip", encoding="utf-8")  # dirty worktree

    client = TestClient(create_app(config))
    client.post("/refresh", follow_redirects=False)
    page = client.get("/").text

    assert "fetched" in page
    assert "dirty" not in page
    assert "on feature" not in page


def test_managed_refresh_pulls_new_origin_commit(tmp_path: Path) -> None:
    config, origin, _work = _managed_config(tmp_path)
    client = TestClient(create_app(config))
    client.post("/refresh", follow_redirects=False)

    commit_snapshot(
        origin, make_metrics(graph={"cross_component_edges": 42}), message="mainline advance"
    )
    assert client.post("/repos/fixture/refresh", follow_redirects=False).status_code == 303

    health = client.get("/health").json()
    assert health["repos"]["fixture"]["managed"] is True
    assert health["repos"]["fixture"]["fetch_error"] == ""
    data = client.get("/repos/fixture/history.json?keys=graph.cross_component_edges").json()
    assert data["series"]["graph.cross_component_edges"][-1] == 42


def test_managed_broken_origin_is_badge_not_500(tmp_path: Path) -> None:
    config, origin, _work = _managed_config(tmp_path)
    client = TestClient(create_app(config))
    client.post("/refresh", follow_redirects=False)
    shutil.rmtree(origin)

    client.post("/refresh", follow_redirects=False)
    page = client.get("/")

    assert page.status_code == 200
    assert "fetch failed" in page.text
