"""Suppressions: checks switched off in place, counted from the source text.

A ``# type: ignore``, a ``# noqa``, a ``# pragma: no cover`` and a skipped
test are each a small accepted debt with no review date. One of them is
usually right (a gap in a third-party stub, a branch no test can reach); the
count is what nothing else watches. It is read from comments and decorators
only, so no linter, type checker or test run is involved and the snapshot stays
a pure function of the tree.

What counts as what:

* ``type_ignores``: ``# type: ignore`` and ``# pyright: ignore`` (with or
  without codes), and a rule switched off for a whole file
  (``# pyright: reportX=false``, ``# mypy: ignore-errors``). Python only.
* ``lint_suppressions``: ``# noqa`` (also ``# ruff: noqa``, ``# flake8: noqa``),
  ``# pylint: disable`` and ``# nosec``. In C++: ``NOLINT``, ``NOLINTNEXTLINE``
  and ``NOLINTBEGIN``. ``# fmt: off`` is layout, not a check, and is not counted.
  One Python comment counts once a kind, however many tools it names.
* ``no_cover_pragmas``: ``# pragma: no cover`` and ``# pragma: no branch``. In
  C++: the ``LCOV_EXCL_`` and ``GCOVR_EXCL_`` markers that open an exclusion.
* ``skipped_tests``: tests that never run or are expected to fail, whatever the
  machine: ``pytest.mark.skip`` and an ``xfail`` with no condition, on a test,
  on its class, in the module's ``pytestmark`` or in a ``pytest.param``; the
  ``unittest`` equivalents; a test whose body opens with ``pytest.skip``.
  In C++: a GoogleTest named ``DISABLED_``.
* ``conditional_skips``: a skip that depends on the run (``skipif``, an
  ``xfail`` with a condition, a ``pytest.skip`` further down a test or under
  an ``if``, ``importorskip``, ``GTEST_SKIP``). Reported as context and never a
  budget: a test that needs a tool this machine lacks is not the same debt.

The comment counts cover the measured source, per module. Skips are counted in
the project's own tests. A marker inside a string literal is not a comment and
is not counted.
"""

from __future__ import annotations

import ast
import io
import pathlib
import re
import tokenize
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from tests.guardrail._common import LANGUAGE, REPO_ROOT

# The repository-wide counts a [budgets] entry can ratchet.
KINDS = ("type_ignores", "lint_suppressions", "no_cover_pragmas", "skipped_tests")
# Counts this language has no equivalent of: absent from the snapshot and
# reported as unmeasured, never as zero.
UNSUPPORTED = ("type_ignores",) if LANGUAGE == "cpp" else ()

# A Python directive opens a comment, or a part of one after a further hash
# sign: one comment can hold a type suppression and then a lint suppression.
_PYTHON = {
    "type_ignores": re.compile(
        r"(type:\s*ignore\b|pyright:\s*ignore\b|pyright:.*=\s*(false|none)\b"
        + r"|mypy:\s*(ignore-errors|disable-error-code)\b)"
    ),
    "lint_suppressions": re.compile(
        r"(noqa\b|(ruff|flake8):\s*noqa\b|pylint:\s*disable\b|nosec\b)", re.IGNORECASE
    ),
    "no_cover_pragmas": re.compile(r"pragma:?\s*no\s*(cover|branch)\b", re.IGNORECASE),
}
# Most files hold none: a word every marker contains, or the attribute every
# skip is reached through, decides whether a file is worth tokenizing or
# parsing at all.
_PYTHON_HINT = re.compile(r"ignore|pyright|disable|noqa|nosec|pragma", re.IGNORECASE)
_SKIP_HINT = re.compile(r"\.(skip|xfail|importorskip|expectedFailure)")
# clang-tidy and the coverage tools find their markers anywhere in a comment.
# The markers that close a block (NOLINTEND, ..._EXCL_STOP) open nothing.
_CPP = {
    "lint_suppressions": re.compile(r"\bNOLINT(?:NEXTLINE|BEGIN)?(?![A-Z])"),
    "no_cover_pragmas": re.compile(r"\b(?:LCOV|GCOVR?)_EXCL_(?!\w*STOP)\w+"),
}
# Comments and the literals a comment marker could hide in, in source order.
_CPP_TOKEN = re.compile(
    r"//[^\n]*"
    + r"|/\*.*?\*/"
    + r'|R"([^()\\\s]{0,16})\(.*?\)\1"'
    + r'|"(?:\\.|[^"\\\n])*"'
    + r"|'(?:\\.|[^'\\\n])*'",
    re.DOTALL,
)
_CPP_DISABLED = re.compile(
    r"\bTEST(?:_F|_P)?\s*\(\s*(?:DISABLED_\w+\s*,\s*\w+|\w+\s*,\s*DISABLED_\w+)\s*\)"
)
_CPP_RUNTIME_SKIP = re.compile(r"\bGTEST_SKIP\s*\(")


def _python_comments(text: str) -> list[str]:
    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    return [token.string for token in tokens if token.type == tokenize.COMMENT]


def _cpp_comments(text: str) -> list[str]:
    found = (match.group() for match in _CPP_TOKEN.finditer(text))
    return [token for token in found if token.startswith(("//", "/*"))]


def comment_counts(text: str, language: str = "python") -> Counter[str]:
    """How many suppressions of each kind the comments of one source hold."""
    counts: Counter[str] = Counter()
    if language == "cpp":
        for comment in _cpp_comments(text):
            for kind, marker in _CPP.items():
                counts[kind] += len(marker.findall(comment))
        return counts
    for comment in _python_comments(text) if _PYTHON_HINT.search(text) else ():
        parts = [part.strip() for part in comment.split("#")]
        for kind, marker in _PYTHON.items():
            # Once a comment: the same line silenced for two linters is one decision.
            counts[kind] += any(marker.match(part) for part in parts)
    return counts


# --------------------------------------------------------------------------- #
# Skipped tests
# --------------------------------------------------------------------------- #
_ALWAYS = ("mark.skip", "unittest.skip", "unittest.expectedFailure")
_DEPENDS = ("mark.skipif", "unittest.skipIf", "unittest.skipUnless", "pytest.importorskip")
_XFAIL = ("mark.xfail",)
_OUTRIGHT = ("pytest.skip", "pytest.xfail")


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed([*parts, node.id])) if isinstance(node, ast.Name) else ""


def _names(node: ast.expr, wanted: tuple[str, ...]) -> bool:
    name = _dotted(node.func if isinstance(node, ast.Call) else node)
    return any(name == want or name.endswith("." + want) for want in wanted)


def _always(mark: ast.expr) -> bool:
    """Whether a mark switches its test off on every run."""
    if _names(mark, _ALWAYS):
        return True
    if not _names(mark, _XFAIL):
        return False
    if not isinstance(mark, ast.Call):
        return True
    return not mark.args and all(keyword.arg != "condition" for keyword in mark.keywords)


def _marks(value: ast.expr | None) -> list[ast.expr]:
    """The marks in a ``pytestmark`` or ``marks=`` value: one, or a list of them."""
    if value is None:
        return []
    return list(value.elts) if isinstance(value, ast.List | ast.Tuple) else [value]


def _module_marks(tree: ast.Module) -> list[ast.expr]:
    return [
        mark
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
        for mark in _marks(node.value)
    ]


_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def _opens_with_a_skip(test: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr]:
    """The ``pytest.skip`` a test's body starts with, if it does: nothing can run
    before it. One further down may sit behind an early return."""
    body = test.body[1:] if ast.get_docstring(test) is not None else test.body
    first = body[0].value if body and isinstance(body[0], ast.Expr) else None
    return [first] if isinstance(first, ast.Call) and _names(first, _OUTRIGHT) else []


def _tests(body: list[ast.stmt], inherited: list[ast.expr]) -> Iterable[list[ast.expr]]:
    """Every test function under ``body``, as what switches it off on every run."""
    for node in body:
        if isinstance(node, ast.ClassDef):
            yield from _tests(node.body, inherited + node.decorator_list)
        elif isinstance(node, _FUNCTION) and node.name.startswith("test"):
            marks = [m for m in inherited + node.decorator_list if _always(m)]
            yield marks + _opens_with_a_skip(node)


def _python_skips(text: str) -> Counter[str]:
    if not _SKIP_HINT.search(text):
        return Counter()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        # A file under tests/ that is not Python a test run could collect: a
        # fixture written to be broken. It holds no test to skip.
        return Counter()
    skipped, used = 0, set()
    for off in _tests(tree.body, _module_marks(tree)):
        skipped += bool(off)
        used |= {id(node) for node in off}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _names(node, ("pytest.param",)):
            marks = [m for k in node.keywords if k.arg == "marks" for m in _marks(k.value)]
            off = [m for m in marks if _always(m)]
            skipped += len(off)
            used |= {id(m) for m in off}
    # Every other mention of a skip is one that depends on the run.
    every = (*_ALWAYS, *_DEPENDS, *_XFAIL, *_OUTRIGHT)
    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    depends = sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call | ast.Attribute)
        and id(node) not in called
        and id(node) not in used
        and _names(node, every)
    )
    return Counter(skipped_tests=skipped, conditional_skips=depends)


def skip_counts(text: str, language: str = "python") -> Counter[str]:
    """Tests one test file switches off outright, and skips that depend on the run."""
    if language != "cpp":
        return _python_skips(text)
    code = _CPP_TOKEN.sub(" ", text)
    return Counter(
        skipped_tests=len(_CPP_DISABLED.findall(code)),
        conditional_skips=len(_CPP_RUNTIME_SKIP.findall(code)),
    )


# --------------------------------------------------------------------------- #
def suppression_metrics(
    modules: Mapping[str, list[pathlib.Path]], test_files: list[pathlib.Path]
) -> dict[str, Any]:
    """The snapshot's ``suppressions`` section.

    Totals for the repository, then only the modules and test files that hold
    any, each with only the kinds it holds.
    """
    totals: Counter[str] = Counter()
    per_module: dict[str, dict[str, int]] = {}
    per_test_file: dict[str, dict[str, int]] = {}
    for module, paths in sorted(modules.items()):
        counts: Counter[str] = Counter()
        for path in paths:
            counts += comment_counts(path.read_text(encoding="utf-8"), LANGUAGE)
        totals += counts
        if +counts:
            per_module[module] = dict(sorted((+counts).items()))
    for path in sorted(test_files):
        counts = skip_counts(path.read_text(encoding="utf-8"), LANGUAGE)
        totals += counts
        if +counts:
            name = path.relative_to(REPO_ROOT).as_posix()
            per_test_file[name] = dict(sorted((+counts).items()))
    measured = [kind for kind in (*KINDS, "conditional_skips") if kind not in UNSUPPORTED]
    return {
        **{kind: totals[kind] for kind in sorted(measured)},
        "modules": per_module,
        "test_files": per_test_file,
    }
