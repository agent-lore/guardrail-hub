"""Shape signals: what the size thresholds cannot see (the ``shape`` metrics).

Every review threshold says "too big". The cheapest way under one is to
scatter the code: a helper with one caller, a function that only forwards its
arguments, a module one other module imports. This scan records those, so the
pull-request report can show what a change added. They are context for a
reviewer and never findings: no threshold, no ``[budgets]`` key, nothing here
blocks. A helper with one caller is fine when it has a name and a reason of its
own; the count is a prompt to imagine deleting it.

Static and deliberately incomplete. A caller is a place the AST shows naming a
first-party function: a bare name, an imported name, a module attribute,
``self.method`` or ``Class.method``. Where callers cannot be seen, a function is
left unjudged, not guessed at: a public method (called through instances), a
decorated function (called by a framework) and a nested function (it has one
scope by construction) carry no ``callers`` count. Tests are not callers: a
function only tests call was extracted for the tests. Python-only; other
languages report no per-function shape.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from tests.guardrail._private_access import _dotted, _import_base, _is_private

_Function = ast.FunctionDef | ast.AsyncFunctionDef
# How far a re-exported name is followed (``pkg.f`` -> ``pkg.mod.f`` -> ...).
_ALIAS_HOPS = 8


@dataclass(frozen=True)
class _Def:
    qualname: str
    node: _Function
    kind: str  # "function" (module level), "method" or "nested"


@dataclass
class _Class:
    methods: dict[str, str] = field(default_factory=dict)
    bases: list[str] = field(default_factory=list)  # as written, resolved later


@dataclass
class _Module:
    name: str
    tree: ast.Module
    # A name bound at module level -> the dotted thing it names.
    bindings: dict[str, str] = field(default_factory=dict)
    imported: set[str] = field(default_factory=set)  # the bindings that are imports
    used: set[str] = field(default_factory=set)  # the bindings some code names


def _nested_functions(fn: _Function) -> Iterator[_Function]:
    """Functions defined directly in *fn*: not inside a class or another function in it."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, _Function):
            yield node
        elif not isinstance(node, ast.ClassDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))


def parameters(fn: _Function, method: bool = False) -> int:
    """How many parameters a caller can pass (``self``/``cls`` of a method excluded)."""
    args = fn.args
    named = [*args.posonlyargs, *args.args]
    if method and named and named[0].arg in {"self", "cls"}:
        named = named[1:]
    return len(named) + len(args.kwonlyargs) + bool(args.vararg) + bool(args.kwarg)


def _only_call(fn: _Function) -> ast.Call | None:
    """The call that is the whole of *fn*'s body (a docstring aside), if it is one."""
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # the docstring
    if len(body) != 1 or not isinstance(body[0], ast.Return | ast.Expr):
        return None
    value = body[0].value
    if isinstance(value, ast.Await):
        value = value.value
    return value if isinstance(value, ast.Call) else None


def forwards(fn: _Function) -> bool:
    """Whether *fn* is one call that passes on nothing but its own parameters.

    ``def save(self, row): return self._store.save(row)`` forwards;
    ``return self._store.save(row, retries=3)`` and ``return len(self._rows)``
    add something of their own and do not.
    """
    call = _only_call(fn)
    if call is None:
        return False
    args = fn.args
    own = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    own |= {a.arg for a in (args.vararg, args.kwarg) if a is not None}
    passed = [a.value if isinstance(a, ast.Starred) else a for a in call.args]
    passed += [keyword.value for keyword in call.keywords]
    return all(isinstance(value, ast.Name) and value.id in own for value in passed)


class _Program:
    """Every first-party function, and where the source names each one."""

    def __init__(self, sources: Mapping[str, tuple[ast.Module, bool]]) -> None:
        self.modules = [_Module(name, tree) for name, (tree, _) in sorted(sources.items())]
        self.by_name = {module.name: module for module in self.modules}
        self.defs: dict[str, list[_Def]] = {}
        self.classes: dict[str, _Class] = {}
        self.aliases: dict[str, str] = {}
        self.callers: dict[str, set[str]] = {}
        for module in self.modules:
            self._bind_imports(module, sources[module.name][1])
            self._collect(module, module.tree, module.name, "function")
        for module in self.modules:
            self._references(module, module.tree, module.name, module.name, None, {})
        for module in self.modules:
            self._count_reexports(module)

    # ── What is defined ───────────────────────────────────────────────────

    def _bind_imports(self, module: _Module, is_package: bool) -> None:
        for node in ast.walk(module.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    self._bind(module, alias.asname or top, alias.name if alias.asname else top)
            elif isinstance(node, ast.ImportFrom):
                base = _import_base(node, module.name, is_package)
                for alias in node.names if base else []:
                    self._bind(module, alias.asname or alias.name, f"{base}.{alias.name}")

    def _bind(self, module: _Module, name: str, target: str) -> None:
        module.bindings[name] = target
        module.imported.add(name)
        self.aliases[f"{module.name}.{name}"] = target

    def _collect(self, module: _Module, node: ast.AST, prefix: str, kind: str) -> None:
        """Record the functions and classes under *node*, named as the complexity scan names them."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _Function):
                qualname = f"{prefix}.{child.name}"
                self.defs.setdefault(qualname, []).append(_Def(qualname, child, kind))
                self._define(module, prefix, child.name, qualname)
                if prefix in self.classes:
                    self.classes[prefix].methods.setdefault(child.name, qualname)
                self._collect(module, child, qualname, "nested")
            elif isinstance(child, ast.ClassDef):
                qualname = f"{prefix}.{child.name}"
                bases = [chain for base in child.bases if (chain := _dotted(base))]
                self.classes[qualname] = _Class(bases=[f"{module.name}:{b}" for b in bases])
                self._define(module, prefix, child.name, qualname)
                self._collect(module, child, qualname, "method")
            else:
                self._collect(module, child, prefix, kind)

    def _define(self, module: _Module, prefix: str, name: str, qualname: str) -> None:
        """A function or class defined at module level binds its name there."""
        if prefix == module.name:
            module.bindings[name] = qualname
            module.imported.discard(name)

    # ── Where each is named ───────────────────────────────────────────────

    def _references(
        self,
        module: _Module,
        node: ast.AST,
        prefix: str,
        scope: str,
        cls: str | None,
        local: dict[str, str],
    ) -> None:
        """Walk *node*; ``scope`` is the outermost function (or class, or module) doing the naming."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _Function):
                qualname = f"{prefix}.{child.name}"
                inner = {
                    **local,
                    **{f.name: f"{qualname}.{f.name}" for f in _nested_functions(child)},
                }
                outer = qualname if scope in self.classes or scope == module.name else scope
                self._references(module, child, qualname, outer, cls, inner)
            elif isinstance(child, ast.ClassDef):
                qualname = f"{prefix}.{child.name}"
                self._references(module, child, qualname, qualname, qualname, local)
            elif isinstance(child, ast.Name | ast.Attribute) and self._named(
                module, child, scope, cls, local
            ):
                continue
            else:
                self._references(module, child, prefix, scope, cls, local)

    def _named(
        self,
        module: _Module,
        expr: ast.Name | ast.Attribute,
        scope: str,
        cls: str | None,
        local: dict[str, str],
    ) -> bool:
        """Record the function *expr* names, if it names one. A store names nothing."""
        chain = _dotted(expr)
        if chain is None or not isinstance(expr.ctx, ast.Load):
            return False
        parts = chain.split(".")
        for end in range(len(parts), 0, -1):  # ``helper.cache_clear`` names ``helper``
            target = self._lookup(module, parts[:end], cls, local)
            if target is not None:
                if target != scope:  # recursion is not a caller
                    self.callers.setdefault(target, set()).add(scope)
                return True
        return False

    def _lookup(
        self, module: _Module, parts: list[str], cls: str | None, local: dict[str, str]
    ) -> str | None:
        head, rest = parts[0], parts[1:]
        if head in {"self", "cls"} and cls is not None:
            return self._method(cls, rest[0]) if len(rest) == 1 else None
        if not rest and head in local:
            return local[head]
        if head not in module.bindings:
            return None
        dotted = self._canonical(".".join([module.bindings[head], *rest]))
        owner, _, attribute = dotted.rpartition(".")
        found = dotted if dotted in self.defs else self._method(owner, attribute)
        if found is not None:
            module.used.add(head)
        return found

    def _canonical(self, dotted: str) -> str:
        """Follow re-exports: the longest aliased prefix is replaced until none is."""
        for _ in range(_ALIAS_HOPS):
            if dotted in self.defs or dotted in self.classes:
                break
            parts = dotted.split(".")
            for end in range(len(parts), 0, -1):
                prefix = ".".join(parts[:end])
                if prefix in self.aliases:
                    dotted = ".".join([self.aliases[prefix], *parts[end:]])
                    break
            else:
                break
        return dotted

    def _method(self, cls: str, name: str) -> str | None:
        """``name`` as *cls* or the nearest first-party base class defines it."""
        seen: set[str] = set()
        pending = [self._canonical(cls)]
        while pending:
            current = pending.pop(0)
            if current in seen or current not in self.classes:
                continue
            seen.add(current)
            if name in self.classes[current].methods:
                return self.classes[current].methods[name]
            pending.extend(self._base(written) for written in self.classes[current].bases)
        return None

    def _base(self, written: str) -> str:
        """A base class as written (``module:chain``) -> the class it names."""
        module, _, chain = written.partition(":")
        head, _, rest = chain.partition(".")
        bound = self.by_name[module].bindings.get(head, head)
        return self._canonical(f"{bound}.{rest}" if rest else bound)

    def _count_reexports(self, module: _Module) -> None:
        """An import nothing in the module uses re-exports the name: the module is a caller."""
        for name in sorted(module.imported - module.used):
            target = self._canonical(module.bindings[name])
            if target in self.defs:
                self.callers.setdefault(target, set()).add(module.name)

    # ── What it adds up to ────────────────────────────────────────────────

    def judged(self, definition: _Def) -> bool:
        """Whether every caller of the function can be seen (see the module docstring)."""
        if definition.node.decorator_list or definition.kind == "nested":
            return False
        return definition.kind == "function" or _is_private(definition.node.name)

    def describe(self, definition: _Def) -> dict[str, Any]:
        row: dict[str, Any] = {
            "line": definition.node.lineno,
            "params": parameters(definition.node, method=definition.kind == "method"),
        }
        if forwards(definition.node):
            row["forwards"] = True
        if self.judged(definition):
            callers = sorted(self.callers.get(definition.qualname, ()))
            row["callers"] = len(callers)
            if len(callers) == 1:
                row["caller"] = callers[0]
        return row


def function_shapes(sources: Mapping[str, tuple[ast.Module, bool]]) -> dict[str, list[dict]]:
    """Qualified name -> one row per definition of it, in source order.

    ``sources`` maps a module's dotted name to its parsed source and whether
    it is a package ``__init__``. A row always has ``line`` and ``params``;
    ``forwards`` when true; ``callers`` when the function is judged, with
    ``caller`` naming it when there is exactly one.
    """
    program = _Program(sources)
    return {
        qualname: [program.describe(d) for d in definitions]
        for qualname, definitions in sorted(program.defs.items())
    }


def importers(edges: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Module -> the first-party modules that import it, sorted (language-blind)."""
    found: dict[str, set[str]] = {}
    for module, imported in edges:
        if module != imported:
            found.setdefault(imported, set()).add(module)
    return {module: sorted(by) for module, by in sorted(found.items())}


def summary(functions: Mapping[str, Mapping[str, Any]], modules: Mapping[str, Mapping]) -> dict:
    """Repository-wide totals of the per-function and per-module shape rows."""
    most = max((stats.get("params", 0) for stats in functions.values()), default=0)
    widest = min((n for n, stats in functions.items() if stats.get("params") == most), default="")
    return {
        "forwarding_functions": sum(1 for s in functions.values() if s.get("forwards")),
        "functions_judged": sum(1 for s in functions.values() if "callers" in s),
        "max_parameters": most,
        "max_parameters_function": widest,
        "single_caller_functions": sum(1 for s in functions.values() if s.get("callers") == 1),
        "single_importer_modules": sum(1 for s in modules.values() if s.get("importers") == 1),
    }
