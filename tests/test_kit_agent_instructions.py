"""The kit's check on a repository's agent-instruction entry point, run for real.

Each test builds a tiny tree in a tmp dir, puts a kit instance in it (the two
kit files the check needs and an ``architecture.toml``) and runs the kit's
``test_agent_instructions.py`` there with pytest in a child process: what a
repo's own ``make test`` does. Nothing here imports the check.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.conftest import git

from guardrail_hub.kit import kit_root

CHECK = "tests/guardrail/test_agent_instructions.py"
_NEEDED = (CHECK, "tests/guardrail/_common.py", "scripts/measure.py", "scripts/quality.py")
_PROJECT = '[project]\nroot_package = "fixture"\n'
INSTRUCTIONS = "# Fixture\n\nRun `make check` before you commit.\n"
BARE = "@AGENTS.md\n"


def kit_instance(root: Path, config: str = "") -> Path:
    """Put the kit files the check needs, and a config, under ``root``."""
    for rel in _NEEDED:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kit_root() / rel, dest)
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "architecture.toml").write_text(_PROJECT + config, encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    return root


def a_repo(root: Path, files: dict[str, str]) -> Path:
    """A git repository holding ``files`` at its root."""
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    return root


def run_check(instance: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GUARDRAIL_")}
    command = [sys.executable, "-m", "pytest", CHECK, "-q", "-rs", "-p", "no:cacheprovider"]
    return subprocess.run(
        command, cwd=instance, env=env, capture_output=True, text=True, check=False
    )


def failure(root: Path, files: dict[str, str]) -> str:
    """What the check says about a repository holding ``files``, which it must refuse."""
    result = run_check(kit_instance(a_repo(root, files)))

    assert result.returncode == 1, result.stdout + result.stderr
    return result.stdout


def passes(result: subprocess.CompletedProcess[str]) -> bool:
    return result.returncode == 0 and "2 passed" in result.stdout


def linked_pair(root: Path, link: str, target: str) -> Path:
    """A kit instance in a repository where ``link`` is a symlink to ``target``."""
    repo = a_repo(root, {target: INSTRUCTIONS})
    (repo / link).symlink_to(target)
    return kit_instance(repo)


def refusal(instance: Path) -> str:
    """What the check says about ``instance``, which it must refuse."""
    result = run_check(instance)

    assert result.returncode == 1, result.stdout + result.stderr
    return result.stdout


def _in_a_checkout(path: Path) -> bool:
    return any((directory / ".git").exists() for directory in (path, *path.parents))


@pytest.fixture
def no_repository(tmp_path: Path) -> Iterator[Path]:
    """A directory with no ``.git`` at or above it.

    ``tmp_path`` is one unless pytest was given a ``--basetemp`` inside a
    checkout; then the system's temporary directory is tried, and the test is
    skipped if that sits in a checkout as well.
    """
    if not _in_a_checkout(tmp_path):
        yield tmp_path
        return
    with tempfile.TemporaryDirectory() as elsewhere:
        path = Path(elsewhere).resolve()
        if _in_a_checkout(path):
            pytest.skip(f"no directory outside a checkout: tried {tmp_path} and {path}")
        yield path


# --- violations --------------------------------------------------------------- #
def test_a_repo_without_agents_md_is_told_to_write_one(tmp_path: Path) -> None:
    said = failure(tmp_path / "repo", {"CLAUDE.md": BARE})

    assert "AGENTS.md is missing. Fix: write the agent instructions in it." in said
    assert "- CLAUDE.md" not in said  # the import line is already right


def test_an_empty_agents_md_is_caught(tmp_path: Path) -> None:
    said = failure(tmp_path / "repo", {"AGENTS.md": "\n \n", "CLAUDE.md": BARE})

    assert "AGENTS.md is empty. Fix: write the agent instructions in it." in said


def test_a_repo_without_claude_md_is_told_the_line_to_write(tmp_path: Path) -> None:
    said = failure(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS})

    assert "CLAUDE.md is missing" in said
    assert "Fix: make @AGENTS.md its only line" in said
    assert "- AGENTS.md" not in said


def test_a_sentence_around_the_import_is_quoted_back(tmp_path: Path) -> None:
    files = {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": "For full information see @AGENTS.md\n"}

    said = failure(tmp_path / "repo", files)

    assert 'CLAUDE.md reads "For full information see @AGENTS.md"' in said
    assert "make @AGENTS.md its only line" in said


def test_instructions_kept_in_claude_md_are_counted_and_sent_to_agents_md(
    tmp_path: Path,
) -> None:
    own = "# Project\n\n@AGENTS.md\n\nAlways run the linter.\n"

    said = failure(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": own})

    assert "CLAUDE.md has 3 lines of text" in said
    assert "move what AGENTS.md does not already say into AGENTS.md" in said
    assert "make @AGENTS.md its only line" in said


def test_an_empty_claude_md_is_caught(tmp_path: Path) -> None:
    said = failure(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": "\n"})

    assert "CLAUDE.md is empty" in said
    assert "make @AGENTS.md its only line" in said


def test_a_repo_that_keeps_everything_in_claude_md_is_told_both_things(tmp_path: Path) -> None:
    said = failure(tmp_path / "repo", {"CLAUDE.md": INSTRUCTIONS})

    assert "AGENTS.md is missing" in said
    assert "CLAUDE.md has 2 lines of text" in said
    assert str(tmp_path / "repo") in said  # which directory was looked at


# --- one file under two names ------------------------------------------------- #
def test_claude_md_linked_to_agents_md_is_told_to_replace_the_link(tmp_path: Path) -> None:
    said = refusal(linked_pair(tmp_path / "repo", "CLAUDE.md", "AGENTS.md"))

    assert "CLAUDE.md is a link to AGENTS.md" in said
    assert "Writing @AGENTS.md to either name overwrites the instructions" in said
    assert "delete the link CLAUDE.md, then create a new file CLAUDE.md" in said
    assert "make @AGENTS.md its only line" not in said  # the fix that would erase them
    assert "- AGENTS.md" not in said  # the instructions are there


def test_replacing_the_linked_claude_md_keeps_the_instructions_and_passes(tmp_path: Path) -> None:
    repo = linked_pair(tmp_path / "repo", "CLAUDE.md", "AGENTS.md")

    (repo / "CLAUDE.md").unlink()
    (repo / "CLAUDE.md").write_text(BARE, encoding="utf-8")
    result = run_check(repo)

    assert passes(result), result.stdout + result.stderr
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == INSTRUCTIONS


def test_the_import_line_written_through_the_link_is_caught(tmp_path: Path) -> None:
    repo = linked_pair(tmp_path / "repo", "CLAUDE.md", "AGENTS.md")
    (repo / "CLAUDE.md").write_text(BARE, encoding="utf-8")  # in place: follows the link
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == BARE  # the instructions are gone

    said = refusal(repo)

    assert "AGENTS.md is only the import @AGENTS.md, so it holds no instructions" in said
    assert "restore them: git log -- :/AGENTS.md :/CLAUDE.md" in said
    assert "CLAUDE.md is a link to AGENTS.md" in said


def test_agents_md_linked_to_claude_md_is_told_to_rename_then_passes(tmp_path: Path) -> None:
    repo = linked_pair(tmp_path / "repo", "AGENTS.md", "CLAUDE.md")

    said = refusal(repo)
    (repo / "AGENTS.md").unlink()
    (repo / "CLAUDE.md").rename(repo / "AGENTS.md")
    (repo / "CLAUDE.md").write_text(BARE, encoding="utf-8")
    result = run_check(repo)

    assert "AGENTS.md is a link to CLAUDE.md" in said
    assert "delete the link AGENTS.md, rename CLAUDE.md to AGENTS.md" in said
    assert "make @AGENTS.md its only line" not in said
    assert passes(result), result.stdout + result.stderr
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == INSTRUCTIONS


def test_the_import_line_written_through_a_linked_agents_md_is_caught(tmp_path: Path) -> None:
    repo = linked_pair(tmp_path / "repo", "AGENTS.md", "CLAUDE.md")
    (repo / "CLAUDE.md").write_text(BARE, encoding="utf-8")  # the only copy of the text

    said = refusal(repo)

    assert "AGENTS.md is only the import @AGENTS.md" in said
    assert "AGENTS.md is a link to CLAUDE.md" in said


def test_a_hard_linked_pair_is_one_file_under_two_names(tmp_path: Path) -> None:
    repo = kit_instance(a_repo(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS}))
    os.link(repo / "AGENTS.md", repo / "CLAUDE.md")

    said = refusal(repo)

    assert "CLAUDE.md and AGENTS.md are one file under two names" in said
    assert "delete CLAUDE.md (AGENTS.md keeps the text)" in said
    assert "make @AGENTS.md its only line" not in said


# --- a link to nothing -------------------------------------------------------- #
@pytest.mark.parametrize(
    ("link", "target"), [("CLAUDE.md", "AGENTS.md"), ("AGENTS.md", "CLAUDE.md")]
)
def test_a_link_to_a_missing_file_is_removed_before_anything_is_written(
    tmp_path: Path, link: str, target: str
) -> None:
    repo = kit_instance(a_repo(tmp_path / "repo", {}))
    (repo / link).symlink_to(target)

    said = refusal(repo)
    (repo / link).unlink()
    after = refusal(repo)
    (repo / "AGENTS.md").write_text(INSTRUCTIONS, encoding="utf-8")
    (repo / "CLAUDE.md").write_text(BARE, encoding="utf-8")
    result = run_check(repo)

    assert f"{link} is a link to {target}, which is not there" in said
    assert f"Fix: delete the link {link} before writing either file" in said
    assert "write the agent instructions in it" not in said  # would go through the link
    assert "make @AGENTS.md its only line" not in said
    assert "AGENTS.md is missing" in after and "CLAUDE.md is missing" in after
    assert passes(result), result.stdout + result.stderr
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == INSTRUCTIONS


def test_a_link_to_a_missing_file_elsewhere_is_named_with_its_target(tmp_path: Path) -> None:
    repo = kit_instance(a_repo(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS}))
    (repo / "CLAUDE.md").symlink_to("docs/gone.md")

    said = refusal(repo)

    assert "CLAUDE.md is a link to docs/gone.md, which is not there" in said
    assert "- AGENTS.md" not in said


# --- an AGENTS.md of imports and nothing else --------------------------------- #
@pytest.mark.parametrize("only", ["@AGENTS.md", "@CLAUDE.md", "@./AGENTS.md", "@./CLAUDE.md"])
def test_an_agents_md_that_only_imports_holds_no_instructions(tmp_path: Path, only: str) -> None:
    said = failure(tmp_path / "repo", {"AGENTS.md": only + "\n", "CLAUDE.md": BARE})

    assert f"AGENTS.md is only the import {only}, so it holds no instructions" in said
    assert "- CLAUDE.md" not in said  # the import line is already right


def test_an_agents_md_of_several_imports_is_counted(tmp_path: Path) -> None:
    only = "@docs/build.md\n\n  @docs/review.md\n"

    said = failure(tmp_path / "repo", {"AGENTS.md": only, "CLAUDE.md": BARE})

    assert "AGENTS.md is only 2 imports, so it holds no instructions" in said
    assert "Codex follows no import" in said


def test_the_history_hint_finds_the_root_files_from_a_nested_instance(tmp_path: Path) -> None:
    repo = a_repo(tmp_path / "mono", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": BARE})
    client = kit_instance(repo / "client")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "all")
    (repo / "AGENTS.md").write_text(BARE, encoding="utf-8")

    said = refusal(client)
    hint = said.split("restore them: ", 1)[1].splitlines()[0].split()

    assert hint == ["git", "log", "--", ":/AGENTS.md", ":/CLAUDE.md"]
    assert "all" in git(client, "log", "--oneline", *hint[2:])  # run where the check ran
    assert git(client, "log", "--oneline", "--", "AGENTS.md", "CLAUDE.md").strip() == ""


def test_an_agents_md_that_names_an_import_among_its_instructions_passes(tmp_path: Path) -> None:
    own = INSTRUCTIONS + "\n@docs/conventions.md\n"
    repo = a_repo(tmp_path / "repo", {"AGENTS.md": own, "CLAUDE.md": BARE})

    result = run_check(kit_instance(repo))

    assert passes(result), result.stdout + result.stderr


# --- the convention kept ------------------------------------------------------ #
@pytest.mark.parametrize("entry", ["@AGENTS.md", "@AGENTS.md\n", "\n\n  @AGENTS.md  \r\n\n"])
def test_the_bare_import_line_passes_whatever_whitespace_surrounds_it(
    tmp_path: Path, entry: str
) -> None:
    repo = a_repo(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": entry})

    result = run_check(kit_instance(repo))

    assert passes(result), result.stdout + result.stderr


def test_a_linked_worktree_is_a_repository_root(tmp_path: Path) -> None:
    repo = kit_instance(a_repo(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": BARE}))
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "all")
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked), "-b", "topic")
    assert (linked / ".git").is_file()

    kept = run_check(linked)
    (linked / "CLAUDE.md").write_text("See @AGENTS.md\n", encoding="utf-8")
    broken = run_check(linked)

    assert passes(kept), kept.stdout + kept.stderr
    assert broken.returncode == 1 and 'CLAUDE.md reads "See @AGENTS.md"' in broken.stdout


def test_a_monorepo_instance_is_judged_by_the_files_at_the_repository_root(
    tmp_path: Path,
) -> None:
    repo = a_repo(tmp_path / "mono", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": BARE})
    server = kit_instance(repo / "server")

    kept = run_check(server)
    (repo / "CLAUDE.md").unlink()
    (server / "AGENTS.md").write_text(INSTRUCTIONS, encoding="utf-8")
    (server / "CLAUDE.md").write_text(BARE, encoding="utf-8")
    broken = run_check(server)

    assert passes(kept), kept.stdout + kept.stderr
    assert broken.returncode == 1 and "CLAUDE.md is missing" in broken.stdout
    assert f"({repo})" in broken.stdout


# --- not checked -------------------------------------------------------------- #
def test_the_switch_turns_the_check_off_and_the_skip_names_it(tmp_path: Path) -> None:
    repo = a_repo(tmp_path / "repo", {"CLAUDE.md": INSTRUCTIONS})

    result = run_check(kit_instance(repo, "\n[conventions]\nagent_instructions = false\n"))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 skipped" in result.stdout
    assert "[conventions] agent_instructions = false" in result.stdout


def test_the_switch_written_as_true_leaves_the_check_on(tmp_path: Path) -> None:
    repo = a_repo(tmp_path / "repo", {"CLAUDE.md": INSTRUCTIONS})

    result = run_check(kit_instance(repo, "\n[conventions]\nagent_instructions = true\n"))

    assert result.returncode == 1 and "AGENTS.md is missing" in result.stdout


def test_a_tree_with_no_git_directory_above_it_is_skipped_never_an_error(
    no_repository: Path,
) -> None:
    exported = kit_instance(no_repository / "exported")

    result = run_check(exported)

    summary = result.stdout.strip().splitlines()[-1]
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 skipped" in summary and "error" not in summary
    assert "no .git at or above" in result.stdout


# --- the switch itself -------------------------------------------------------- #
def test_a_misspelt_switch_is_named_and_switches_nothing_off(tmp_path: Path) -> None:
    repo = a_repo(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": BARE})

    result = run_check(kit_instance(repo, "\n[conventions]\nagent_instruction = false\n"))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Unknown [conventions] settings" in result.stdout
    assert "agent_instruction" in result.stdout
    assert "1 failed, 1 passed" in result.stdout  # the check itself still ran


def test_a_switch_that_is_not_true_or_false_is_refused(tmp_path: Path) -> None:
    repo = a_repo(tmp_path / "repo", {"AGENTS.md": INSTRUCTIONS, "CLAUDE.md": BARE})

    result = run_check(kit_instance(repo, '\n[conventions]\nagent_instructions = "off"\n'))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "agent_instructions must be true or false" in result.stdout
