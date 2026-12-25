"""Change-coupling tests: path mapping, git mining, and pair extraction."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.conftest import commit_files, git, make_monorepo, make_repo

from guardrail_hub import coupling, gitio
from guardrail_hub.archmap import ArchMap, load_archmap
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.models import RepoEntry


def entry_for(repo: Path, subdir: str = "") -> RepoEntry:
    return RepoEntry(name="fixture", path=repo, family="test", subdir=subdir)


# --- archmap ------------------------------------------------------------------ #
def test_archmap_python_module_naming(fixture_repo: Path) -> None:
    arch = load_archmap(entry_for(fixture_repo), "HEAD")

    assert arch is not None
    assert arch.module_of("src/fixture/core.py") == "fixture.core"
    assert arch.module_of("src/fixture/__init__.py") == "fixture"
    assert arch.module_of("src/fixture/web/views.py") == "fixture.web.views"
    assert arch.module_of("docs/architecture.toml") is None
    assert arch.module_of("src/fixture/data.json") is None
    assert arch.module_of("tests/test_core.py") is None


def test_archmap_component_longest_prefix(fixture_repo: Path) -> None:
    arch = load_archmap(entry_for(fixture_repo), "HEAD")

    assert arch is not None
    assert arch.component_of("fixture.core") == "Core"
    assert arch.component_of("fixture.core.sub") == "Core"
    assert arch.component_of("fixture.unmapped") is None


def test_archmap_cpp_merges_header_and_impl() -> None:
    arch = ArchMap(
        root_package="agent",
        language="cpp",
        src_prefix="client/src",
        components={"Net": ("agent.net",)},
    )

    assert arch.module_of("client/src/net/control.h") == "agent.net.control"
    assert arch.module_of("client/src/net/control.cpp") == "agent.net.control"
    assert arch.module_of("client/src/net/readme.md") is None


def test_archmap_missing_config_is_none(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    git(repo, "rm", "-q", "docs/architecture.toml")
    git(repo, "commit", "-q", "-m", "no config")

    assert load_archmap(entry_for(repo), "HEAD") is None


def test_archmap_is_the_commits_own_whatever_the_working_tree_says(fixture_repo: Path) -> None:
    committed = load_archmap(entry_for(fixture_repo), "HEAD")
    (fixture_repo / "docs" / "architecture.toml").write_text("not [ toml", encoding="utf-8")

    assert committed is not None
    assert load_archmap(entry_for(fixture_repo), "HEAD") == committed


@pytest.mark.parametrize(
    "config",
    [
        b'[project]\nroot_package = "caf\xe9"\n\n[components]\n',  # not UTF-8
        b'project = "fixture"\n\n[components]\nCore = ["fixture.core"]\n',
        b'[project]\nroot_package = "fixture"\nsrc_layout = ["src"]\n\n[components]\n',
        b'[project]\nroot_package = "fixture"\nlanguage = 3\n\n[components]\n',
    ],
)
def test_a_config_that_says_something_else_is_no_map_and_no_error(
    tmp_path: Path, config: bytes
) -> None:
    repo = make_repo(tmp_path)
    (repo / "docs" / "architecture.toml").write_bytes(config)
    git(repo, "commit", "-q", "-am", "a config in another shape")
    entry = entry_for(repo)

    assert load_archmap(entry, "HEAD") is None
    assert coupling.mine_coupling(entry, "HEAD") == ()


def test_archmap_of_a_checkout_that_cannot_be_read_raises(tmp_path: Path) -> None:
    with pytest.raises(RepoAccessError):
        load_archmap(entry_for(tmp_path / "gone"), "HEAD")


# --- gitio.first_parent_numstat ------------------------------------------------ #
def test_first_parent_numstat_lists_paths_newest_first(fixture_repo: Path) -> None:
    commit_files(fixture_repo, {"src/fixture/core.py": "a = 1\n"}, message="one")
    commit_files(
        fixture_repo,
        {"src/fixture/core.py": "a = 2\n", "src/fixture/web.py": "b = 1\n"},
        message="two",
    )

    commits = gitio.first_parent_numstat(fixture_repo, "HEAD", 10)

    date, subject, files = commits[0]
    assert len(date) == 10  # YYYY-MM-DD
    assert subject == "two"
    assert [p for p, _ in files] == ["src/fixture/core.py", "src/fixture/web.py"]
    assert files[0][1] == 2  # a = 1 -> a = 2: one added + one deleted
    assert [p for p, _ in commits[1][2]] == ["src/fixture/core.py"]


def test_first_parent_numstat_gives_each_commit_s_subject_as_written(fixture_repo: Path) -> None:
    # Separators a text read would cut at, each followed by what a file's churn looks like.
    forged = "9\t9\tsrc/fixture/web.py"
    subject = f"fix(core): a tab\there, a \x01, and\u2028{forged}\r{forged}"
    commit_files(fixture_repo, {"src/fixture/core.py": "a = 1\n"}, message=subject + "\n\nbody")
    commit_files(fixture_repo, {"README.md": "no source\n"}, message="docs only")

    commits = gitio.first_parent_numstat(fixture_repo, "HEAD", 2)

    assert [told for _, told, _ in commits] == ["docs only", subject]
    assert [p for p, _ in commits[1][2]] == ["src/fixture/core.py"]


def test_first_parent_numstat_renames_count_as_new_path(fixture_repo: Path) -> None:
    commit_files(fixture_repo, {"src/fixture/old.py": "x = 1\n" * 30}, message="add")
    git(fixture_repo, "mv", "src/fixture/old.py", "src/fixture/new.py")
    git(fixture_repo, "commit", "-q", "-m", "rename")
    git(fixture_repo, "mv", "src/fixture/new.py", "elsewhere.py")
    git(fixture_repo, "commit", "-q", "-m", "move out")

    commits = gitio.first_parent_numstat(fixture_repo, "HEAD", 10)

    assert [p for p, _ in commits[0][2]] == ["elsewhere.py"]  # bare "old => new" form
    assert [p for p, _ in commits[1][2]] == ["src/fixture/new.py"]  # braced "{old => new}" form


def test_first_parent_numstat_respects_commit_cap(fixture_repo: Path) -> None:
    for i in range(3):
        commit_files(fixture_repo, {"src/fixture/core.py": f"a = {i}\n"}, message=f"c{i}")

    assert len(gitio.first_parent_numstat(fixture_repo, "HEAD", 2)) == 2


def test_first_parent_numstat_reads_a_subject_that_is_not_utf8(fixture_repo: Path) -> None:
    (fixture_repo / "src" / "fixture").mkdir(parents=True)
    (fixture_repo / "src" / "fixture" / "core.py").write_text("a = 1\n", encoding="utf-8")
    message = fixture_repo.parent / "message"
    message.write_bytes(b"fix: caf\xe9 closes\n")
    git(fixture_repo, "add", "-A")
    # An encoding git cannot convert from: the log then gives the bytes as committed.
    git(fixture_repo, "-c", "i18n.commitEncoding=x-nothing", "commit", "-q", "-F", str(message))

    ((_, subject, files), *_) = gitio.first_parent_numstat(fixture_repo, "HEAD", 10)

    assert subject == "fix: caf\ufffd closes"
    assert files == [("src/fixture/core.py", 1)]


# --- coupling.mine_coupling ---------------------------------------------------- #
def test_cross_component_pair_needs_min_support(fixture_repo: Path) -> None:
    entry = entry_for(fixture_repo)
    for i in range(coupling.MIN_CO_CHANGES - 1):
        commit_files(
            fixture_repo,
            {"src/fixture/core.py": f"a = {i}\n", "src/fixture/web.py": f"b = {i}\n"},
            message=f"pair {i}",
        )

    assert coupling.mine_coupling(entry, "HEAD") == ()

    commit_files(
        fixture_repo,
        {"src/fixture/core.py": "a = 9\n", "src/fixture/web.py": "b = 9\n"},
        message="pair 3",
    )
    pairs = coupling.mine_coupling(entry, "HEAD")

    assert len(pairs) == 1
    pair = pairs[0]
    assert (pair.module_a, pair.module_b) == ("fixture.core", "fixture.web")
    assert (pair.component_a, pair.component_b) == ("Core", "Web")
    assert pair.co_changes == coupling.MIN_CO_CHANGES
    assert pair.strength == 1.0
    # same-day fixture commits -> decay weight exactly 1.0 per co-change
    assert pair.weighted_co == float(coupling.MIN_CO_CHANGES)


def test_solo_changes_dilute_strength(fixture_repo: Path) -> None:
    entry = entry_for(fixture_repo)
    for i in range(3):
        commit_files(
            fixture_repo,
            {"src/fixture/core.py": f"a = {i}\n", "src/fixture/web.py": f"b = {i}\n"},
            message=f"pair {i}",
        )
    for i in range(3):
        commit_files(fixture_repo, {"src/fixture/web.py": f"b = 9{i}\n"}, message=f"solo {i}")

    (pair,) = coupling.mine_coupling(entry, "HEAD")

    assert pair.changes_a == 3
    assert pair.changes_b == 6
    assert pair.strength == 1.0  # min(changes) is still the co-changing side


def test_same_component_and_unmapped_pairs_are_excluded(fixture_repo: Path) -> None:
    entry = entry_for(fixture_repo)
    for i in range(3):
        commit_files(
            fixture_repo,
            {"src/fixture/web/a.py": f"a = {i}\n", "src/fixture/web/b.py": f"b = {i}\n"},
            message=f"same-component {i}",
        )
    for i in range(3):
        commit_files(
            fixture_repo,
            {"src/fixture/core.py": f"c = {i}\n", "src/fixture/stray.py": f"s = {i}\n"},
            message=f"unmapped {i}",
        )

    assert coupling.mine_coupling(entry, "HEAD") == ()


def test_mega_commits_are_skipped(fixture_repo: Path) -> None:
    entry = entry_for(fixture_repo)
    for i in range(3):
        commit_files(
            fixture_repo,
            {"src/fixture/core.py": f"a = {i}\n", "src/fixture/web.py": f"b = {i}\n"},
            message=f"pair {i}",
        )
    sweep = {
        f"src/fixture/web/mod{i:02d}.py": "x = 1\n" for i in range(coupling.MAX_COMMIT_MODULES)
    }
    commit_files(fixture_repo, {**sweep, "src/fixture/core.py": "a = 99\n"}, message="sweep")

    (pair,) = coupling.mine_coupling(entry, "HEAD")

    assert pair.co_changes == 3  # the sweep did not inflate the pair
    assert pair.changes_a == 3  # nor the per-module change counts


def test_monorepo_subdir_paths_map(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path, subdir="server")
    entry = entry_for(repo, subdir="server")
    for i in range(3):
        commit_files(
            repo,
            {
                "server/src/fixture/core.py": f"a = {i}\n",
                "server/src/fixture/web.py": f"b = {i}\n",
                "ui/app.ts": f"// {i}\n",
            },
            message=f"pair {i}",
        )

    (pair,) = coupling.mine_coupling(entry, "HEAD")

    assert (pair.module_a, pair.module_b) == ("fixture.core", "fixture.web")


def test_missing_architecture_toml_yields_empty(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "docs" / "architecture.toml").unlink()

    assert coupling.mine_coupling(entry_for(repo), "HEAD") == ()
