"""Module-hotspot tests: numstat mining, decay, normalization, fallbacks."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.conftest import commit_files, git, make_metrics, make_repo

from guardrail_hub.hotspots import (
    HALF_LIFE_DAYS,
    MAX_COMMIT_MODULES,
    MIN_CONVENTION_SHARE,
    commit_type,
    convention_of,
    decay_weight,
    mine_hotspots,
)
from guardrail_hub.models import CommitConvention, RepoEntry


def entry_for(repo: Path) -> RepoEntry:
    return RepoEntry(name="fixture", path=repo, family="test")


def _churn_history(repo: Path) -> None:
    """Three commits touching core (churn 1+2+2), one touching web (churn 1)."""
    for i in range(3):
        commit_files(repo, {"src/fixture/core.py": f"a = {i}\n"}, message=f"core {i}")
    commit_files(repo, {"src/fixture/web.py": "b = 0\n"}, message="web 0")


def test_decay_weight_half_life() -> None:
    assert decay_weight(0) == 1.0
    assert decay_weight(HALF_LIFE_DAYS) == 0.5
    assert decay_weight(2 * HALF_LIFE_DAYS) == 0.25


def test_missing_architecture_toml_is_empty(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "docs" / "architecture.toml").unlink()

    assert mine_hotspots(entry_for(repo), "HEAD", make_metrics()) == ()


def test_no_source_history_is_empty(fixture_repo: Path) -> None:
    # the fixture's commits touch only docs/ — nothing maps to a module
    assert mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics()) == ()


def test_churn_ranks_and_normalizes(fixture_repo: Path) -> None:
    _churn_history(fixture_repo)

    rows = {r.module: r for r in mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())}

    core, web = rows["fixture.core"], rows["fixture.web"]
    # same-day fixture commits -> decay weight exactly 1.0, churn == raw lines
    assert core.churn == 5.0  # +1, then 1+1 twice
    assert core.commits == 3
    assert (core.component, core.sloc, core.max_complexity) == ("Core", 200, 6)
    assert core.score == round(5.0 * 6 * 100 / 200, 1)
    assert web.churn == 1.0
    assert web.score == round(1.0 * 3 * 100 / 100, 1)
    assert core.score > web.score


def test_net_zero_refactor_still_counts(fixture_repo: Path) -> None:
    commit_files(fixture_repo, {"src/fixture/core.py": "a = 1\nb = 2\n"}, message="add")
    commit_files(fixture_repo, {"src/fixture/core.py": "a = 9\nb = 8\n"}, message="rewrite")

    rows = {r.module: r for r in mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())}

    # the rewrite kept the line count identical (invisible to snapshot deltas)
    # but numstat sees 2 added + 2 deleted
    assert rows["fixture.core"].churn == 2.0 + 4.0


def test_deleted_module_is_not_a_hotspot(fixture_repo: Path) -> None:
    commit_files(fixture_repo, {"src/fixture/gone.py": "x = 1\n"}, message="add gone")
    git(fixture_repo, "rm", "-q", "src/fixture/gone.py")
    git(fixture_repo, "commit", "-q", "-m", "remove gone")

    rows = mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())

    assert all(r.module != "fixture.gone" for r in rows)


def test_fallback_without_modules_map_uses_component_complexity(fixture_repo: Path) -> None:
    _churn_history(fixture_repo)
    metrics = make_metrics()
    del metrics["modules"]  # pre-1.5.0 snapshot shape

    rows = {r.module: r for r in mine_hotspots(entry_for(fixture_repo), "HEAD", metrics)}

    core = rows["fixture.core"]
    assert (core.sloc, core.max_complexity) == (0, 6)  # component-level fallback
    assert core.score == round(5.0 * 6, 1)  # raw product, no normalization


def test_no_metrics_at_all_ranks_by_raw_churn(fixture_repo: Path) -> None:
    _churn_history(fixture_repo)

    rows = {r.module: r for r in mine_hotspots(entry_for(fixture_repo), "HEAD", None)}

    assert rows["fixture.core"].score == 5.0  # max(1, 0) complexity guard
    assert rows["fixture.core"].max_complexity == 0


def test_mega_commits_are_skipped(fixture_repo: Path) -> None:
    _churn_history(fixture_repo)
    sweep = {f"src/fixture/web/mod{i:02d}.py": "x = 1\n" for i in range(MAX_COMMIT_MODULES)}
    commit_files(fixture_repo, {**sweep, "src/fixture/core.py": "a = 99\n"}, message="sweep")

    rows = {r.module: r for r in mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())}

    assert rows["fixture.core"].commits == 3  # the sweep did not count


# --- fix commits ---------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("subject", "kind"),
    [
        ("fix: a crash on an empty file", "fix"),
        ("fix(parser): a crash on an empty file", "fix"),
        ("fix!: drop the old flag", "fix"),
        ("fix(api)!: drop the old flag (#12)", "fix"),
        ("Fix: a crash", "fix"),
        ("feat: fix the layout while adding search", "feat"),
        ("revert: fix: a crash on an empty file", "revert"),  # undoing a fix is not a fix
        ('Revert "fix: a crash on an empty file"', None),
        ("fix a crash", None),
        ("fix:a crash", None),
        ("fixes: a crash", None),
        ("hotfix: a crash", None),
        ("Note: fix: this is prose", None),
        ("Merge pull request #7 from someone/fix/crash", None),
        ("", None),
    ],
)
def test_a_commit_s_kind_is_the_conventional_type_its_subject_opens_with(
    subject: str, kind: str | None
) -> None:
    assert commit_type(subject) == kind


def _same_change(repo: Path, module: str, kinds: list[str]) -> None:
    """One commit per kind, each changing one line of ``module``'s file."""
    for i, kind in enumerate(kinds):
        commit_files(repo, {f"src/fixture/{module}.py": f"a = {i}\n"}, message=f"{kind}: {i}")


def test_three_fixes_show_as_fix_churn_where_three_features_do_not(fixture_repo: Path) -> None:
    _same_change(fixture_repo, "core", ["fix", "fix(core)", "fix!"])
    _same_change(fixture_repo, "web", ["feat", "feat", "refactor"])
    metrics = make_metrics()
    metrics["modules"]["fixture.web"] = dict(metrics["modules"]["fixture.core"])

    rows = mine_hotspots(entry_for(fixture_repo), "HEAD", metrics)

    fixed, featured = sorted(rows, key=lambda r: -r.fixes.churn)
    assert (fixed.module, featured.module) == ("fixture.core", "fixture.web")
    assert (fixed.fixes.commits, fixed.fixes.churn, fixed.fixes.share) == (3, 5.0, 1.0)
    assert (featured.fixes.commits, featured.fixes.churn, featured.fixes.share) == (0, 0.0, 0.0)
    # Evidence only: the same size of change gives the same churn and the same score.
    assert (fixed.churn, fixed.commits, fixed.score) == (
        featured.churn,
        featured.commits,
        featured.score,
    )


def test_a_module_s_fix_share_is_its_fix_commits_over_all_its_commits(fixture_repo: Path) -> None:
    _same_change(fixture_repo, "core", ["feat", "fix", "feat", "chore"])

    (core,) = mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())

    assert (core.commits, core.fixes.commits, core.fixes.share) == (4, 1, 0.25)
    assert core.fixes.churn == 2.0  # the second commit: one line out, one in
    assert core.churn == 7.0


def test_a_repo_that_rarely_names_the_kind_of_change_has_partial_fix_figures(
    fixture_repo: Path,
) -> None:
    # The fixture's first commit is untyped too: 1 typed subject of 4.
    _same_change(fixture_repo, "core", ["fix"])
    for i in range(2):
        commit_files(fixture_repo, {"src/fixture/core.py": f"b = {i}\n"}, message=f"Mend it {i}")

    (core,) = mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())

    assert core.fixes.convention == CommitConvention(prefixed=1, commits=4, partial=True)
    assert core.fixes.commits == 1  # counted, and marked as an undercount


def test_a_repo_that_names_the_kind_of_change_has_whole_fix_figures(fixture_repo: Path) -> None:
    _same_change(fixture_repo, "core", ["fix", "feat", "docs"])
    _same_change(fixture_repo, "web", ["chore"])

    rows = mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())

    # Every row carries the repo's figure: 4 typed subjects of 5 mined.
    typed = CommitConvention(prefixed=4, commits=5, partial=False)
    assert {r.fixes.convention for r in rows} == {typed}


def test_a_fix_that_sweeps_the_repo_counts_for_no_module(fixture_repo: Path) -> None:
    _same_change(fixture_repo, "core", ["feat"])
    sweep = {f"src/fixture/web/mod{i:02d}.py": "x = 1\n" for i in range(MAX_COMMIT_MODULES)}
    commit_files(fixture_repo, {**sweep, "src/fixture/core.py": "a = 99\n"}, message="fix: sweep")

    rows = {r.module: r for r in mine_hotspots(entry_for(fixture_repo), "HEAD", make_metrics())}

    assert (rows["fixture.core"].commits, rows["fixture.core"].fixes.commits) == (1, 0)


@pytest.mark.parametrize(("typed", "partial"), [(0, True), (5, True), (6, False), (10, False)])
def test_fix_figures_are_partial_under_the_stated_share_of_typed_subjects(
    typed: int, partial: bool
) -> None:
    assert MIN_CONVENTION_SHARE == 0.6
    subjects = ["feat: x"] * typed + ["Mend it"] * (10 - typed)

    convention = convention_of([("2026-01-01", subject, []) for subject in subjects])

    assert convention == CommitConvention(prefixed=typed, commits=10, partial=partial)


def test_no_history_says_nothing_about_fixes() -> None:
    assert convention_of([]) == CommitConvention(prefixed=0, commits=0, partial=True)
