"""Unit tests for the worktree scanner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.conftest import git, make_metrics, make_monorepo, make_repo

from guardrail_hub.models import RepoEntry
from guardrail_hub.repo_scan import scan


def test_scan_healthy_repo(fixture_entry: RepoEntry) -> None:
    snapshot = scan(fixture_entry)

    assert snapshot.status.present and snapshot.status.is_git
    assert snapshot.status.branch == "main"
    assert snapshot.status.on_default_branch and not snapshot.status.dirty
    assert snapshot.schema == 1
    assert snapshot.has_metrics
    assert {b.key for b in snapshot.budgets} == {
        "cross_component_module_edges",
        "component_cycles",
        "module_cycles",
    }
    assert [c.name for c in snapshot.components] == ["Core", "Web"]
    assert snapshot.components[0].tier == "Core"
    assert snapshot.components[1].tier == "Entrypoints"
    assert "metrics.json" not in snapshot.docs  # only .md files listed


def test_scan_missing_checkout(tmp_path: Path) -> None:
    entry = RepoEntry(name="ghost", path=tmp_path / "nope", family="test")

    snapshot = scan(entry)

    assert not snapshot.status.present
    assert "not found" in snapshot.status.error
    assert not snapshot.has_metrics and snapshot.budgets == ()


def test_scan_of_a_path_that_cannot_be_looked_at(tmp_path: Path) -> None:
    # A name the filesystem refuses: looking at it is an error, not "not there".
    unlookable = tmp_path / ("x" * 300)

    snapshot = scan(RepoEntry(name="odd", path=unlookable, family="test"))

    assert snapshot.status.present  # nothing says it is gone
    assert "cannot read" in snapshot.status.error
    assert not snapshot.status.readable


@pytest.mark.parametrize(
    "damage",
    [b"\n[budgets\n", b"\n# caf\xe9\n"],
    ids=["an unfinished table header", "a comment that is not UTF-8"],
)
def test_a_config_that_is_not_valid_toml_is_said_not_shown_as_no_budgets(
    tmp_path: Path, damage: bytes
) -> None:
    repo = make_repo(tmp_path, snapshots=[make_metrics()])
    config = repo / "docs" / "architecture.toml"
    config.write_bytes(config.read_bytes() + damage)

    snapshot = scan(RepoEntry(name="fixture", path=repo, family="test"))

    assert "docs/architecture.toml is not valid TOML" in snapshot.status.error
    assert snapshot.status.readable  # what the commit holds, so it is kept


def test_a_source_root_that_is_a_link_to_itself_is_invalid_provenance(tmp_path: Path) -> None:
    # The snapshot is the repo's, and so is where it says its source is.
    scope = {"source_root": "loop", "source_suffixes": [".py"]}
    provenance = {"scope": scope, "source_hash": "0" * 64}
    repo = make_repo(tmp_path, snapshots=[make_metrics(measurement=provenance)])
    (repo / "loop").symlink_to(repo / "loop")

    snapshot = scan(RepoEntry(name="fixture", path=repo, family="test"))

    assert snapshot.measurement_status == "invalid"
    assert "Symlink loop" in snapshot.measurement_note


def test_scan_plain_directory(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    snapshot = scan(RepoEntry(name="plain", path=plain, family="test"))

    assert snapshot.status.present and not snapshot.status.is_git
    assert "not a git repository" in snapshot.status.error


def test_scan_feature_branch_and_dirty(fixture_entry: RepoEntry) -> None:
    git(fixture_entry.path, "checkout", "-q", "-b", "feature/x")
    (fixture_entry.path / "scratch.txt").write_text("x", encoding="utf-8")

    snapshot = scan(fixture_entry)

    assert snapshot.status.branch == "feature/x"
    assert not snapshot.status.on_default_branch
    assert snapshot.status.dirty
    assert snapshot.has_metrics  # badges, not gates


def test_scan_repo_without_metrics(fixture_entry: RepoEntry) -> None:
    (fixture_entry.path / "docs" / "generated" / "metrics.json").unlink()

    snapshot = scan(fixture_entry)

    assert not snapshot.has_metrics
    assert "no metrics.json" in snapshot.status.error
    assert all(b.level == "unknown" for b in snapshot.budgets)


def test_scan_malformed_metrics(fixture_entry: RepoEntry) -> None:
    path = fixture_entry.path / "docs" / "generated" / "metrics.json"
    path.write_text("{broken", encoding="utf-8")

    snapshot = scan(fixture_entry)

    assert not snapshot.has_metrics
    assert "unreadable metrics.json" in snapshot.status.error


def test_scan_reads_worktree_not_head(fixture_entry: RepoEntry) -> None:
    path = fixture_entry.path / "docs" / "generated" / "metrics.json"
    path.write_text(json.dumps(make_metrics(schema=42)), encoding="utf-8")

    snapshot = scan(fixture_entry)

    assert snapshot.schema == 42  # uncommitted edit is visible ("now" = worktree)


def test_scan_subdir_entry_reads_under_subdir(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path, subdir="server")
    entry = RepoEntry(name="mono-server", path=repo, family="test", subdir="server")

    snapshot = scan(entry)

    assert snapshot.status.error == ""
    assert snapshot.has_metrics
    assert snapshot.budgets  # architecture.toml found under the subdir
    assert "metrics.json" not in snapshot.status.error


def test_scan_missing_subdir_is_badge_not_crash(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path, subdir="server")
    entry = RepoEntry(name="mono-client", path=repo, family="test", subdir="client")

    snapshot = scan(entry)

    assert not snapshot.has_metrics
    assert "subdir 'client' not found" in snapshot.status.error
