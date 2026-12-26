"""Unit tests for the git subprocess seam, against real fixture repos."""

from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path

import pytest
from tests.conftest import (
    clone_of,
    commit_files,
    commit_snapshot,
    git,
    git_killed_on,
    make_metrics,
    make_repo,
)

from guardrail_hub import gitio
from guardrail_hub.errors import GitSignalled, RepoAccessError


def test_basic_state(fixture_repo: Path) -> None:
    assert gitio.is_git_repo(fixture_repo)
    assert gitio.current_branch(fixture_repo) == "main"
    assert len(gitio.head_sha(fixture_repo)) == 40
    assert not gitio.is_dirty(fixture_repo)


def test_not_a_repo(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    assert not gitio.is_git_repo(plain)
    with pytest.raises(RepoAccessError):
        gitio.head_sha(plain)


def test_dirty_detection(fixture_repo: Path) -> None:
    (fixture_repo / "scratch.txt").write_text("x", encoding="utf-8")

    assert gitio.is_dirty(fixture_repo)


def test_branch_tip(fixture_repo: Path) -> None:
    assert gitio.branch_tip(fixture_repo, "main") == gitio.head_sha(fixture_repo)
    assert gitio.branch_tip(fixture_repo, "nope") is None


def test_branch_tip_of_a_repo_that_cannot_be_asked_is_not_a_missing_branch(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()

    for unreadable in (not_a_repo, tmp_path / "gone"):
        with pytest.raises(RepoAccessError):
            gitio.branch_tip(unreadable, "main")


def test_a_checkout_git_cannot_start_in_is_a_repo_that_cannot_be_read(tmp_path: Path) -> None:
    # The path is a file: git is installed and never starts. That is neither
    # git's own refusal nor a missing git, and it is still the repo's problem.
    a_file = tmp_path / "checkout"
    a_file.write_text("not a directory")

    assert not gitio.is_git_repo(a_file)
    for ask in (
        gitio.head_sha,
        lambda repo: gitio.branch_tip(repo, "main"),
        lambda repo: gitio.blob_bytes(repo, "0" * 40),
        lambda repo: gitio.export_tree(repo, "HEAD", tmp_path / "out"),
    ):
        with pytest.raises(RepoAccessError, match=r"cannot run git in .*checkout"):
            ask(a_file)


def test_a_git_that_could_not_say_is_not_a_directory_without_a_repo(
    fixture_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # False is for what was found out: no such directory, or git's own no.
    assert not gitio.is_git_repo(tmp_path / "gone")

    with monkeypatch.context() as killed:
        git_killed_on(killed, tmp_path / "bin", "--is-inside-work-tree")
        with pytest.raises(GitSignalled):
            gitio.is_git_repo(fixture_repo)

    def no_more_processes(*args: object, **more: object) -> None:
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    with monkeypatch.context() as short_of_processes:
        short_of_processes.setattr(subprocess, "run", no_more_processes)
        with pytest.raises(RepoAccessError, match="cannot run git"):
            gitio.is_git_repo(fixture_repo)

    assert gitio.is_git_repo(fixture_repo)


def test_first_parent_log_and_show(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, snapshots=[make_metrics(schema=1), make_metrics(schema=2)])

    log = gitio.first_parent_log(repo, "main", "docs/generated/metrics.json")

    assert len(log) == 2
    sha, date = log[0]
    assert len(sha) >= 7 and len(date) == 10
    assert '"schema": 1' in gitio.show_file(repo, sha, "docs/generated/metrics.json")


def test_first_parent_excludes_side_branch(fixture_repo: Path) -> None:
    git(fixture_repo, "checkout", "-q", "-b", "side")
    commit_snapshot(fixture_repo, make_metrics(schema=99), message="side edit")
    git(fixture_repo, "checkout", "-q", "main")
    git(fixture_repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    log = gitio.first_parent_log(fixture_repo, "main", "docs/generated/metrics.json")

    # initial snapshot + the merge commit itself; the side commit is not a point
    shas = [sha for sha, _ in log]
    side_sha = git(fixture_repo, "rev-parse", "--short", "side").strip()
    assert side_sha not in shas
    assert len(log) == 2


def test_show_missing_file_raises(fixture_repo: Path) -> None:
    sha = gitio.head_sha(fixture_repo)

    with pytest.raises(RepoAccessError):
        gitio.show_file(fixture_repo, sha, "does/not/exist.json")


def test_remote_url_round_trip(fixture_repo: Path, tmp_path: Path) -> None:
    work = clone_of(fixture_repo, tmp_path / "work")

    assert gitio.remote_url(work) == str(fixture_repo)
    gitio.set_remote_url(work, "/elsewhere/repo")
    assert gitio.remote_url(work) == "/elsewhere/repo"


def test_remote_url_missing_remote(fixture_repo: Path) -> None:
    with pytest.raises(RepoAccessError):
        gitio.remote_url(fixture_repo)


def test_clone_checks_out_branch(fixture_repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "clones" / "fixture"

    gitio.clone(str(fixture_repo), dest, "main")

    assert gitio.is_git_repo(dest)
    assert gitio.current_branch(dest) == "main"
    assert gitio.head_sha(dest) == gitio.head_sha(fixture_repo)


def test_fetch_and_checkout_reset_fast_forward(fixture_repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "clone"
    gitio.clone(str(fixture_repo), dest, "main")
    commit_snapshot(fixture_repo, make_metrics(schema=2), message="new origin commit")

    gitio.fetch(dest, "main")
    gitio.checkout_reset(dest, "main")

    assert gitio.head_sha(dest) == gitio.head_sha(fixture_repo)
    assert gitio.branch_tip(dest, "main") == gitio.head_sha(fixture_repo)
    assert '"schema": 2' in (dest / "docs" / "generated" / "metrics.json").read_text(
        encoding="utf-8"
    )


def test_checkout_reset_converges_after_force_push(fixture_repo: Path, tmp_path: Path) -> None:
    commit_snapshot(fixture_repo, make_metrics(schema=2), message="doomed")
    dest = tmp_path / "clone"
    gitio.clone(str(fixture_repo), dest, "main")
    git(fixture_repo, "reset", "-q", "--hard", "HEAD~1")
    commit_snapshot(fixture_repo, make_metrics(schema=3), message="rewritten")

    gitio.fetch(dest, "main")
    gitio.checkout_reset(dest, "main")

    assert gitio.head_sha(dest) == gitio.head_sha(fixture_repo)
    assert not gitio.is_dirty(dest)


def test_checkout_reset_creates_renamed_default_branch(fixture_repo: Path, tmp_path: Path) -> None:
    dest = tmp_path / "clone"
    gitio.clone(str(fixture_repo), dest, "main")
    git(fixture_repo, "branch", "-q", "-m", "main", "trunk")

    gitio.fetch(dest, "trunk")
    gitio.checkout_reset(dest, "trunk")

    assert gitio.current_branch(dest) == "trunk"
    assert gitio.branch_tip(dest, "trunk") == gitio.head_sha(fixture_repo)


def test_first_parent_commits_limit_keeps_the_newest_oldest_first(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, snapshots=[make_metrics(schema=i) for i in (1, 2, 3)])
    everything = gitio.first_parent_commits(repo, "main", ".")

    newest_two = gitio.first_parent_commits(repo, "main", ".", limit=2)

    assert len(everything) == 3
    assert newest_two == everything[1:]


def test_export_tree_extracts_a_commit_without_touching_the_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, snapshots=[make_metrics(schema=1), make_metrics(schema=2)])
    first = gitio.first_parent_commits(repo, "main", ".")[0][0]
    (repo / "README.md").write_text("edited, uncommitted\n", encoding="utf-8")
    dest = tmp_path / "export"
    dest.mkdir()

    gitio.export_tree(repo, first, dest)

    assert (dest / "README.md").read_text(encoding="utf-8") == "fixture\n"
    assert '"schema": 1' in (dest / "docs" / "generated" / "metrics.json").read_text(
        encoding="utf-8"
    )
    assert not (dest / ".git").exists()
    assert (repo / "README.md").read_text(encoding="utf-8") == "edited, uncommitted\n"


def test_export_tree_of_a_subdir_keeps_its_prefix(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    sha = gitio.head_sha(repo)
    dest = tmp_path / "export"
    dest.mkdir()

    gitio.export_tree(repo, sha, dest, "docs")

    assert (dest / "docs" / "architecture.toml").is_file()
    assert not (dest / "README.md").exists()


def test_export_tree_unknown_commit_raises(fixture_repo: Path, tmp_path: Path) -> None:
    with pytest.raises(RepoAccessError, match="git archive"):
        gitio.export_tree(fixture_repo, "0" * 40, tmp_path)


def test_a_failed_export_never_quotes_the_archive_as_what_git_said(
    fixture_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # git that fails without a word on stderr, part way through writing the archive.
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nprintf 'HALF AN ARCHIVE'\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent), prepend=os.pathsep)

    with pytest.raises(RepoAccessError) as raised:
        gitio.export_tree(fixture_repo, "0" * 40, tmp_path / "out")

    assert "git archive" in str(raised.value)
    assert "ARCHIVE" not in str(raised.value)


def test_tree_blobs_lists_direct_children_unquoted_with_blob_ids(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    folder = repo / "docs" / "architecture-exceptions"
    (folder / "archive").mkdir(parents=True)
    (folder / "café.toml").write_bytes(b"limit = 1\n")
    (folder / "archive" / "old.toml").write_bytes(b"limit = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "exceptions", "--no-verify")

    blobs = dict(gitio.tree_blobs(repo, "HEAD", "docs/architecture-exceptions/"))

    assert list(blobs) == ["docs/architecture-exceptions/café.toml"]  # archive/ is not read
    assert gitio.blob_bytes(repo, blobs["docs/architecture-exceptions/café.toml"]) == b"limit = 1\n"


def test_tree_entries_give_the_size_and_mode_before_anything_is_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    commit_files(repo, {"docs/adr/0001-a.md": "# A\n", "docs/adr/deep/0002-b.md": "# B\n"})
    (repo / "docs" / "adr" / "0003-link.md").symlink_to("0001-a.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a link", "--no-verify")

    entries = {
        path: (mode, size) for path, mode, _, size in gitio.tree_entries(repo, "HEAD", "docs/adr/")
    }

    assert entries == {
        "docs/adr/0001-a.md": ("100644", 4),
        "docs/adr/0003-link.md": (gitio.SYMLINK_MODE, 9),
    }
    assert gitio.tree_entries(repo, "HEAD", "docs/none/") == []


def test_blobs_bytes_reads_several_blobs_in_one_process(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    files = {
        "docs/adr/0001-a.md": "# A\n",
        "docs/adr/0002-b.md": "",
        "docs/adr/0003-c.md": "x\n\ny",
    }
    commit_files(repo, files)
    oids = {path: oid for path, _, oid, _ in gitio.tree_entries(repo, "HEAD", "docs/adr/")}

    contents = gitio.blobs_bytes(repo, [*oids.values(), oids["docs/adr/0001-a.md"]])

    assert {path: contents[oid] for path, oid in oids.items()} == {
        path: text.encode() for path, text in files.items()
    }
    assert gitio.blobs_bytes(repo, []) == {}


def test_blobs_bytes_refuses_what_is_not_a_blob_it_holds(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    with pytest.raises(RepoAccessError):
        gitio.blobs_bytes(repo, ["HEAD"])
    with pytest.raises(RepoAccessError):
        gitio.blobs_bytes(repo, ["0" * 40])  # an object id, and no object
    with pytest.raises(RepoAccessError):
        gitio.blobs_bytes(repo, [git(repo, "rev-parse", "HEAD^{tree}").strip()])


def test_blob_bytes_refuses_anything_but_an_object_id(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    with pytest.raises(RepoAccessError):
        gitio.blob_bytes(repo, "HEAD:docs/architecture.toml")
