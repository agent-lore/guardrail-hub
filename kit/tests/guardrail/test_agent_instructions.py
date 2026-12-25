"""A repository's agent instructions have one entry point: ``AGENTS.md``.

Codex reads ``AGENTS.md`` and does not follow an ``@`` import. Claude Code
reads ``CLAUDE.md`` and does. So the instructions live in ``AGENTS.md`` and
``CLAUDE.md`` is the one line ``@AGENTS.md``: both agents then read the same
text. Anything else in ``CLAUDE.md`` reaches one agent and not the other, and
a sentence around the import ("see @AGENTS.md") is where that starts.

Both files are looked for at the repository root: the nearest directory, at
or above the project this kit measures, that holds ``.git``. A monorepo keeps
its kit instances in subdirectories, and a linked worktree's ``.git`` is a
file. A tree with no ``.git`` above it (an exported commit) is not checked.

This is a convention, not an architectural invariant. A repository that
organises its instructions another way turns the check off in
``docs/architecture.toml``::

    [conventions]
    agent_instructions = false
"""

from __future__ import annotations

import pathlib

import pytest
from tests.guardrail._common import REPO_ROOT, load_architecture

INSTRUCTIONS = "AGENTS.md"
ENTRY = "CLAUDE.md"
IMPORT_LINE = "@" + INSTRUCTIONS
SETTING = "agent_instructions"
# A lone line up to this long is quoted back; anything more is counted.
_QUOTABLE = 60


def _conventions() -> object:
    """The ``[conventions]`` table, whatever the config holds under that name."""
    return load_architecture().get("conventions", {})


def _repository_root() -> pathlib.Path | None:
    """The nearest directory at or above the measured project holding ``.git``."""
    for directory in (REPO_ROOT, *REPO_ROOT.parents):
        if (directory / ".git").exists():
            return directory
    return None


def _text(path: pathlib.Path) -> str | None:
    """The file's text with the white space around it gone; None if no file."""
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace").strip()


def _problems(instructions: str | None, entry: str | None) -> list[str]:
    """What is wrong with the two files, each with its fix."""
    problems = []
    if not instructions:
        state = "missing" if instructions is None else "empty"
        problems.append(f"{INSTRUCTIONS} is {state}. Fix: write the agent instructions in it.")
    if not entry:
        state = "missing" if entry is None else "empty"
        problems.append(f"{ENTRY} is {state}. Fix: make {IMPORT_LINE} its only line.")
    elif entry != IMPORT_LINE:
        lines = [line for line in entry.splitlines() if line.strip()]
        if len(lines) == 1 and len(entry) <= _QUOTABLE:
            found = f'reads "{entry}"'
        else:
            found = f"has {len(lines)} line{'s' if len(lines) > 1 else ''} of text"
        problems.append(
            f"{ENTRY} {found}. Fix: move what {INSTRUCTIONS} does not already say "
            + f"into {INSTRUCTIONS}, then make {IMPORT_LINE} its only line."
        )
    return problems


def test_conventions_settings_are_known() -> None:
    """A misspelt switch would leave the check on with nothing to say why."""
    conventions = _conventions()
    assert isinstance(conventions, dict), "[conventions] must be a table"
    unknown = sorted(set(conventions) - {SETTING})
    assert not unknown, (
        f"Unknown [conventions] settings in docs/architecture.toml: {unknown}. "
        + f"The one setting is {SETTING} (true or false)."
    )
    value = conventions.get(SETTING, True)
    assert isinstance(value, bool), f"[conventions] {SETTING} must be true or false, not {value!r}."


def test_claude_md_is_the_one_line_import_of_agents_md() -> None:
    conventions = _conventions()
    if isinstance(conventions, dict) and conventions.get(SETTING) is False:
        pytest.skip(f"[conventions] {SETTING} = false in docs/architecture.toml")
    root = _repository_root()
    if root is None:
        pytest.skip(f"no .git at or above {REPO_ROOT}: not a repository checkout")
    problems = _problems(_text(root / INSTRUCTIONS), _text(root / ENTRY))
    assert not problems, (
        f"Agent instructions at the repository root ({root}):\n"
        + "\n".join(f"  - {problem}" for problem in problems)
        + f"\n{INSTRUCTIONS} holds the instructions and {ENTRY} is the one line "
        + f"{IMPORT_LINE}, so Codex and Claude Code read the same text."
    )
