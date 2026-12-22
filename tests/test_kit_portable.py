"""The canonical kit must pass the lint of every repo it is installed in, as it is.

Three of those repos lint at 88 columns, the canon is formatted at 100, and an
upgrade replaces kit files whole. A repo's formatter rewraps code, but it never
breaks a comment, a docstring or a string literal: one of those over 88 columns
had to be reflowed by hand in each repo, on every upgrade. So the canon keeps
them short enough, and splits a long literal with an explicit ``+`` (an
implicit concatenation reads as a missing comma, and GitHub code quality says so).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tokenize
from pathlib import Path

from guardrail_hub.kit import kit_root

NARROWEST = 88
_BETWEEN = {tokenize.NL, tokenize.COMMENT}
_ENDS = {tokenize.STRING, tokenize.FSTRING_END}
_STARTS = {tokenize.STRING, tokenize.FSTRING_START}


def _kit_sources() -> list[Path]:
    return sorted(p for p in kit_root().rglob("*.py") if "__pycache__" not in p.parts)


def _ruff(*args: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "ruff", *args]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_the_kit_passes_an_88_column_lint_once_that_repo_s_formatter_has_run(
    tmp_path: Path,
) -> None:
    width = ["--isolated", "--line-length", str(NARROWEST)]
    for source in _kit_sources():
        copy = tmp_path / source.relative_to(kit_root())
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, copy)
    assert _ruff("format", *width, str(tmp_path)).returncode == 0

    lint = _ruff("check", *width, "--select", "E501", "--output-format", "concise", str(tmp_path))

    assert lint.returncode == 0, (
        f"kit lines an {NARROWEST}-column repo's formatter cannot shorten "
        + "(wrap the comment or docstring, split the literal with `+`):\n"
        + lint.stdout.replace(f"{tmp_path}/", "")
    )


def test_the_kit_never_joins_string_literals_without_an_operator() -> None:
    implicit: list[str] = []
    for source in _kit_sources():
        previous = None
        with source.open("rb") as handle:
            for token in tokenize.tokenize(handle.readline):
                if token.type in _BETWEEN:
                    continue
                if previous in _ENDS and token.type in _STARTS:
                    implicit.append(f"{source.relative_to(kit_root())}:{token.start[0]}")
                previous = token.type

    assert not implicit, f"implicit string concatenation in the kit, use `+`: {implicit}"
