"""The canonical kit must pass the lint of every repo it is installed in, as it is.

Three of those repos lint at 88 columns, the canon is formatted at 100, and an
upgrade replaces kit files whole. A repo's formatter rewraps code, but it never
breaks a comment, a docstring or a string literal: one of those over 88 columns
had to be reflowed by hand in each repo, on every upgrade. So the canon keeps
them short enough, and splits a long literal with an explicit ``+`` (an
implicit concatenation reads as a missing comma, and GitHub code quality says so).

A repo also sorts the kit's imports with its own settings, and the next upgrade
replaces a file only while its logic is still the kit's. Sorting for Python
3.11 or later must leave it so. An older target takes ``tomllib`` for a
third-party module and moves the import, unless the repo names it standard
library: the upgrade's next steps say so.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

from guardrail_hub.kit import kit_root
from guardrail_hub.upgrade import digest, text_digest

NARROWEST = 88
# Ruff settings a repo may sort the kit with: a target that knows ``tomllib``,
# or an older one told that it is standard library.
SORTERS = {
    "py311": ["--target-version", "py311"],
    "py313": ["--target-version", "py313"],
    "py310, tomllib named": [
        "--target-version",
        "py310",
        "--config",
        'lint.isort.extra-standard-library = ["tomllib"]',
    ],
}
_BETWEEN = {tokenize.NL, tokenize.COMMENT}
_ENDS = {tokenize.STRING, tokenize.FSTRING_END}
_STARTS = {tokenize.STRING, tokenize.FSTRING_START}


def _kit_sources() -> list[Path]:
    return sorted(p for p in kit_root().rglob("*.py") if "__pycache__" not in p.parts)


def _ruff(*args: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "ruff", *args]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _formatted_copy(into: Path, *settings: str) -> None:
    for source in _kit_sources():
        copy = into / source.relative_to(kit_root())
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, copy)
    assert _ruff("format", *settings, str(into)).returncode == 0


def test_the_kit_passes_an_88_column_lint_once_that_repo_s_formatter_has_run(
    tmp_path: Path,
) -> None:
    width = ["--isolated", "--line-length", str(NARROWEST)]
    _formatted_copy(tmp_path, *width)

    lint = _ruff("check", *width, "--select", "E501", "--output-format", "concise", str(tmp_path))

    assert lint.returncode == 0, (
        f"kit lines an {NARROWEST}-column repo's formatter cannot shorten "
        + "(wrap the comment or docstring, split the literal with `+`):\n"
        + lint.stdout.replace(f"{tmp_path}/", "")
    )


@pytest.mark.parametrize("sorter", SORTERS)
def test_a_repo_s_formatter_and_import_sorter_leave_every_file_one_the_upgrade_replaces(
    tmp_path: Path, sorter: str
) -> None:
    """Sorted by a repo that knows none of the hub's first-party packages."""
    settings = ["--isolated", "--line-length", str(NARROWEST), *SORTERS[sorter]]
    _formatted_copy(tmp_path, *settings)

    fixed = _ruff("check", *settings, "--select", "I", "--fix", str(tmp_path))

    assert fixed.returncode == 0, f"the import sorter did not run:\n{fixed.stdout}{fixed.stderr}"
    moved = [
        str(path)
        for path in (source.relative_to(kit_root()) for source in _kit_sources())
        if digest(str(path), (tmp_path / path).read_text(encoding="utf-8"))
        != digest(str(path), (kit_root() / path).read_text(encoding="utf-8"))
    ]
    assert not moved, f"the next upgrade would refuse these as edited in the repo: {moved}"
    reworded = [
        str(path)
        for path in (source.relative_to(kit_root()) for source in _kit_sources())
        if text_digest(str(path), (tmp_path / path).read_text(encoding="utf-8"))
        != text_digest(str(path), (kit_root() / path).read_text(encoding="utf-8"))
    ]
    assert not reworded, f"every upgrade would name these as reworded in the repo: {reworded}"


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
