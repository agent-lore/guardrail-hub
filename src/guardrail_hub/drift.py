"""Kit drift: normalized comparison of a repo's kit copy against the canonical kit.

Comparison is AST-based so formatting (the repos disagree on ruff line-length),
comments (pyright-ignore annotations), and docstrings (genericized per repo)
all vanish — what remains is real logic drift. Adapter files are only expected
where the repo's ``docs/architecture.toml`` enables the adapter, and files the
repo added on top of the kit report as informational ``extra``.

A file the same in logic can still be written differently: an older kit's
comments, a docstring reworded in the repo. ``written_dump`` is the second
fingerprint that sees that, and a report says which files it is true of
without calling them drift.
"""

from __future__ import annotations

import ast
import inspect
import io
import tokenize
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from guardrail_hub.kit import KitFile, kit_version, load_manifest
from guardrail_hub.models import DriftReport, FileDrift, RepoEntry

VERSION_FILE = "tests/guardrail/KIT_VERSION"
PRE_HUB = "pre-hub"
UNREADABLE = "unreadable"

# Files legitimately present in a kit application that are not manifest content.
_KNOWN_COMPANIONS = {"KIT_VERSION", "__init__.py"}


_Documented = ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef


def _docstrings(tree: ast.Module) -> list[tuple[_Documented, ast.Constant]]:
    """Each docstring of the module, its classes and its functions, with the node it opens."""
    owners: list[_Documented] = [tree]
    owners += [node for node in ast.walk(tree) if isinstance(node, _Documented) and node != tree]
    found = []
    for owner in owners:
        first = owner.body[0] if owner.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            found.append((owner, first.value))
    return found


def _strip_docstrings(tree: ast.Module) -> None:
    """Remove docstring statements from the module and every class/function."""
    for owner, _ in _docstrings(tree):
        del owner.body[0]
        if not owner.body:
            owner.body.append(ast.Pass())


def _string_parts(node: ast.expr) -> list[ast.expr] | None:
    """The concatenable pieces of a string-ish node (None = not a string)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node]
    if isinstance(node, ast.JoinedStr):
        return list(node.values)
    return None


class _FoldStringConcat(ast.NodeTransformer):
    """Fold ``"a" + "b"`` (and the f-string equivalents) into one literal.

    Splitting a long literal into explicitly ``+``-joined parts is how the
    88-width ports satisfy both their line length and GitHub code quality's
    implicit-concatenation-in-a-list rule — a formatting decision, not logic
    drift, so normalize it away like whitespace. Adjacent constant pieces are
    merged exactly the way CPython's parser merges implicitly concatenated
    literals, so the fold reproduces the canonical AST byte-for-byte.
    """

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        if not isinstance(node.op, ast.Add):
            return node
        left, right = _string_parts(node.left), _string_parts(node.right)
        if left is None or right is None:
            return node
        merged: list[ast.expr] = []
        for part in left + right:
            if (
                merged
                and isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and isinstance(merged[-1], ast.Constant)
                and isinstance(merged[-1].value, str)
            ):
                merged[-1] = ast.copy_location(ast.Constant(merged[-1].value + part.value), part)
            else:
                merged.append(part)
        if len(merged) == 1 and isinstance(merged[0], ast.Constant):
            return ast.copy_location(merged[0], node)
        return ast.copy_location(ast.JoinedStr(values=merged), node)


def normalized_ast_dump(source: str) -> str:
    """Formatting-, comment-, and docstring-immune fingerprint of Python source."""
    tree = ast.parse(source)
    _strip_docstrings(tree)
    tree = _FoldStringConcat().visit(tree)
    return ast.dump(tree, include_attributes=False)


def _comments(source: str) -> list[str]:
    """Every comment in order, without its ``#`` and with runs of blanks as one space."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError as exc:
        raise SyntaxError(str(exc)) from exc
    return [
        " ".join(token.string.lstrip("#").split())
        for token in tokens
        if token.type == tokenize.COMMENT
    ]


def written_dump(source: str) -> str:
    """Fingerprint of how Python source is written, which only its layout cannot move.

    It keeps what ``normalized_ast_dump`` drops: every comment, every docstring
    and where a literal is split with ``+``. It holds no line break, indent,
    quote style, parenthesis or trailing comma, and a docstring counts without
    its indentation. So a file a formatter rewrapped at another width has the
    dump of the file it was given, and a file with one word of a comment
    changed does not.
    """
    tree = ast.parse(source)
    for _, docstring in _docstrings(tree):
        cleaned = inspect.cleandoc(str(docstring.value)).splitlines()
        docstring.value = "\n".join(line.rstrip() for line in cleaned)
    return "\n".join([ast.dump(tree, include_attributes=False), *_comments(source)])


def _table(architecture: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """A table of architecture.toml, empty when the repo wrote something else under that name."""
    found = architecture.get(name, {})
    return found if isinstance(found, Mapping) else {}


def _adapters_enabled(architecture: Mapping[str, Any]) -> set[str]:
    enabled = set()
    if _table(architecture, "tool_catalog").get("include_modules"):
        enabled.add("adapter-tool-catalog")
    if _table(architecture, "containers").get("stores"):
        enabled.add("adapter-containers")
    if _table(architecture, "project").get("language") == "cpp":
        enabled.add("adapter-cpp")
    return enabled


def _load_architecture(repo: Path) -> Mapping[str, Any]:
    """What the repo's config says ({}: it has none). Raises OSError where it
    is there and cannot be read, and ValueError where it is not valid TOML:
    neither is a repo that turns no adapter on, and to read one as such calls
    a drifted adapter file an extra."""
    path = repo / "docs" / "architecture.toml"
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _resolve(repo: Path, kit_file: KitFile) -> Path | None:
    for candidate in (kit_file.path, *kit_file.alt_paths):
        if (repo / candidate).is_file():
            return repo / candidate
    return None


def kit_copies(root: Path) -> list[tuple[KitFile, Path | None]]:
    """Each kit file a repo is expected to hold, with where it was found (None: missing).

    An adapter's files are expected only when the repo's architecture.toml
    turns that adapter on. Raises OSError or ValueError where that config
    cannot be read or is not valid TOML.
    """
    enabled = _adapters_enabled(_load_architecture(root))
    return [
        (kit_file, _resolve(root, kit_file))
        for kit_file in load_manifest()
        if not kit_file.role.startswith("adapter-") or kit_file.role in enabled
    ]


def _compare_python(kit_file: KitFile, found: Path) -> FileDrift:
    try:
        canonical, actual = kit_file.source(), found.read_text(encoding="utf-8")
        same = normalized_ast_dump(canonical) == normalized_ast_dump(actual)
    except (SyntaxError, OSError, UnicodeDecodeError) as exc:
        return FileDrift(path=kit_file.path, role=kit_file.role, status="error", detail=str(exc))
    if same:
        return FileDrift(
            path=kit_file.path,
            role=kit_file.role,
            status="same",
            text_differs=_written_differently(canonical, actual),
        )
    return FileDrift(
        path=kit_file.path,
        role=kit_file.role,
        status="differs",
        detail="logic differs from canonical (formatting/docstrings already ignored)",
    )


def _written_differently(canonical: str, actual: str) -> bool:
    """Whether a copy the same in logic has other comments, docstrings or literal splits.

    An identical copy, which most are, is not parsed a second time to find that out.
    """
    if canonical == actual:
        return False
    try:
        return written_dump(actual) != written_dump(canonical)
    except SyntaxError:
        return False


def _extras(repo: Path, manifest: tuple[KitFile, ...]) -> list[FileDrift]:
    guardrail = repo / "tests" / "guardrail"
    if not guardrail.is_dir():
        return []
    known = {Path(f.path).name for f in manifest} | {
        Path(alt).name for f in manifest for alt in f.alt_paths
    }
    extras: list[FileDrift] = []
    for path in sorted(guardrail.iterdir()):
        if not path.is_file() or path.name in known or path.name in _KNOWN_COMPANIONS:
            continue
        if path.suffix not in (".py", ".md"):
            continue
        extras.append(
            FileDrift(
                path=f"tests/guardrail/{path.name}",
                role="repo-local",
                status="extra",
                detail="repo-local addition on top of the kit (fine)",
            )
        )
    return extras


def installed_version(repo: Path) -> str:
    """What a repo's version marker holds: ``PRE_HUB`` without one, ``UNREADABLE`` if blank or not text."""
    path = repo / VERSION_FILE
    if not path.is_file():
        return PRE_HUB
    try:
        return path.read_text(encoding="utf-8").strip() or UNREADABLE
    except (OSError, UnicodeDecodeError):
        return UNREADABLE


def compare_repo(entry: RepoEntry) -> DriftReport:
    """Drift report for one registered repo (never raises for repo-side problems).

    A checkout that is not there or cannot be read, or whose config cannot be
    interpreted, gets a report with ``unread`` set and no files: nothing was
    compared, which is neither a clean kit nor one with every file missing.
    """
    try:
        if not entry.root.is_dir():
            return _unread(entry, f"checkout not found at {entry.root}")
        return _compared(entry)
    except OSError as exc:
        return _unread(entry, f"cannot read {entry.root}: {exc}")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return _unread(entry, f"docs/architecture.toml is not valid TOML: {exc}")


def _unread(entry: RepoEntry, why: str) -> DriftReport:
    return DriftReport(
        repo=entry.name, kit_version=kit_version(), installed_version=UNREADABLE, unread=why
    )


def _compared(entry: RepoEntry) -> DriftReport:
    manifest = load_manifest()
    architecture = _load_architecture(entry.root)
    enabled = _adapters_enabled(architecture)

    results: list[FileDrift] = []
    for kit_file in manifest:
        adapter = kit_file.role.startswith("adapter-")
        found = _resolve(entry.root, kit_file)
        if adapter and kit_file.role not in enabled:
            if found is not None:
                results.append(
                    FileDrift(
                        path=kit_file.path,
                        role=kit_file.role,
                        status="extra",
                        detail="adapter file present but its config section is not populated",
                    )
                )
            continue  # adapter not enabled and file absent: not expected, not reported
        if found is None:
            results.append(FileDrift(path=kit_file.path, role=kit_file.role, status="missing"))
            continue
        if kit_file.is_python:
            results.append(_compare_python(kit_file, found))
        else:
            results.append(
                FileDrift(
                    path=kit_file.path, role=kit_file.role, status="same", detail="presence only"
                )
            )
    results.extend(_extras(entry.root, manifest))
    return DriftReport(
        repo=entry.name,
        kit_version=kit_version(),
        installed_version=installed_version(entry.root),
        files=tuple(results),
    )
