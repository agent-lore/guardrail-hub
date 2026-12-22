"""Unit tests for the kit's shape scan: callers, forwarding, parameters, importers."""

from __future__ import annotations

import ast
import textwrap

from tests.guardrail import _shape


def shapes(sources: dict[str, str], packages: tuple[str, ...] = ("pkg",)) -> dict[str, dict]:
    """The first definition of every function in ``sources`` (module name -> code)."""
    parsed = {
        name: (ast.parse(textwrap.dedent(text)), name in packages) for name, text in sources.items()
    }
    return {name: rows[0] for name, rows in _shape.function_shapes(parsed).items()}


# --- callers ----------------------------------------------------------------- #
def test_a_helper_one_function_calls_names_its_caller() -> None:
    found = shapes(
        {
            "pkg.a": """
            def run(x):
                return _helper(x) + _helper(x + 1)

            def _helper(x):
                return x * 2
            """
        }
    )

    # Called twice, from one place: one caller.
    assert (found["pkg.a._helper"]["callers"], found["pkg.a._helper"]["caller"]) == (1, "pkg.a.run")
    assert found["pkg.a.run"]["callers"] == 0  # nothing in the source calls it


def test_a_helper_two_functions_call_is_earning_its_keep() -> None:
    found = shapes(
        {
            "pkg.a": """
            def load(x):
                return _clean(x)

            def save(x):
                return _clean(x)

            def _clean(x):
                return x.strip()
            """
        }
    )

    assert found["pkg.a._clean"]["callers"] == 2
    assert "caller" not in found["pkg.a._clean"]


def test_callers_are_found_across_modules_however_the_name_was_imported() -> None:
    found = shapes(
        {
            "pkg.a": "def helper(x):\n    return x\n",
            "pkg.b": "from pkg.a import helper\n\ndef one(x):\n    return helper(x)\n",
            "pkg.c": "import pkg.a as a\n\ndef two(x):\n    return a.helper(x)\n",
            "pkg.d": "from .a import helper as h\n\ndef three(x):\n    return h(x)\n",
            "pkg.e": "import pkg.a\n\ndef four(x):\n    return pkg.a.helper(x)\n",
        }
    )

    assert found["pkg.a.helper"]["callers"] == 4


def test_passing_a_function_along_is_naming_it_and_recursion_is_not() -> None:
    found = shapes(
        {
            "pkg.a": """
            def walk(node):
                return [walk(child) for child in node]

            def schedule(pool):
                pool.submit(_job)
                _job.cache_clear()

            def _job():
                return 1
            """
        }
    )

    assert found["pkg.a.walk"]["callers"] == 0
    assert found["pkg.a._job"]["caller"] == "pkg.a.schedule"


def test_a_closure_s_call_belongs_to_the_function_that_holds_it() -> None:
    found = shapes(
        {
            "pkg.a": """
            def build():
                def inner():
                    return _piece()
                return inner() + _piece()

            def _piece():
                return 1
            """
        }
    )

    assert found["pkg.a._piece"]["caller"] == "pkg.a.build"


def test_only_functions_whose_callers_can_be_seen_are_judged() -> None:
    found = shapes(
        {
            "pkg.a": """
            import functools

            class Store:
                def save(self, row):
                    return self._write(row)

                def _write(self, row):
                    return row

                @functools.cache
                def _cached(self):
                    return 1

            @functools.cache
            def registered():
                return 1

            def outer():
                def inner():
                    return 1
                return inner()
            """
        }
    )

    assert found["pkg.a.Store._write"]["caller"] == "pkg.a.Store.save"
    # A public method is called through instances, a decorated function by
    # whatever decorated it, a nested function only ever by its parent.
    for unjudged in ("Store.save", "Store._cached", "registered", "outer.inner"):
        assert "callers" not in found[f"pkg.a.{unjudged}"], unjudged


def test_a_base_class_helper_called_from_two_subclasses_has_two_callers() -> None:
    found = shapes(
        {
            "pkg.base": """
            class Base:
                def _emit(self, event):
                    return event
            """,
            "pkg.a": """
            from pkg.base import Base

            class One(Base):
                def run(self):
                    return self._emit("one")

            class Two(Base):
                def run(self):
                    return Base._emit(self, "two")
            """,
        }
    )

    assert found["pkg.base.Base._emit"]["callers"] == 2


def test_a_name_the_package_re_exports_has_the_package_as_a_caller() -> None:
    found = shapes(
        {
            "pkg": "from pkg.a import api, internal\n\n__all__ = ['api']\n\ninternal()\n",
            "pkg.a": "def api():\n    return 1\n\ndef internal():\n    return 2\n",
            "pkg.b": "from pkg import api\n\ndef use():\n    return api()\n",
        }
    )

    # Re-exported and used once: public surface, so two callers, not one.
    assert found["pkg.a.api"]["callers"] == 2
    # Imported and called by the package itself: that is its one caller.
    assert found["pkg.a.internal"]["caller"] == "pkg"


# --- names are read in their own scope ---------------------------------------- #
def test_a_parameter_hides_the_module_function_of_the_same_name() -> None:
    found = shapes(
        {
            "pkg.a": """
            def parse(x):
                return x

            def process(parse, x):
                return parse(x)  # its parameter, not the function above

            def tidy(rows):
                return sorted(rows, key=lambda parse: parse.n)
            """
        }
    )

    assert found["pkg.a.parse"]["callers"] == 0


def test_a_local_variable_hides_the_name_and_a_local_import_binds_it_there_only() -> None:
    found = shapes(
        {
            "pkg.web": "def serve():\n    return 1\n",
            "pkg.cli": """
            def build(sub):
                serve = sub.add_parser("serve")  # a parser, not pkg.web.serve
                serve.add_argument("--port")
                return serve

            def run():
                from pkg.web import serve
                return serve()
            """,
        }
    )

    assert found["pkg.web.serve"]["callers"] == 1
    assert found["pkg.web.serve"]["caller"] == "pkg.cli.run"


def test_two_functions_importing_the_same_name_from_different_modules_call_different_things() -> (
    None
):
    found = shapes(
        {
            "pkg.a": "def load():\n    return 1\n",
            "pkg.b": "def load():\n    return 2\n",
            "pkg.c": """
            def one():
                from pkg.a import load
                return load()

            def two():
                from pkg.b import load
                return load()
            """,
        }
    )

    assert found["pkg.a.load"]["caller"] == "pkg.c.one"
    assert found["pkg.b.load"]["caller"] == "pkg.c.two"


def test_a_name_bound_two_ways_in_one_scope_names_nothing() -> None:
    found = shapes(
        {
            "pkg.a": "def helper():\n    return 1\n",
            "pkg.b": """
            from pkg.a import helper

            helper = cached(helper)  # the import or the wrapper? Not guessed at.

            def use():
                return helper()

            def also(flag):
                from pkg.a import helper
                if flag:
                    helper = None
                return helper
            """,
        }
    )

    assert found["pkg.a.helper"]["callers"] == 0


def test_a_default_argument_is_read_where_the_function_is_defined() -> None:
    found = shapes(
        {
            "pkg.a": """
            def parse(x):
                return x

            def run(x):
                return parse(x)

            def callback(x, parse=parse):  # the default is the module's parse
                return parse(x)  # the body's is the parameter
            """
        }
    )

    # An injectable callback is a second user of parse, not a hidden one.
    assert found["pkg.a.parse"]["callers"] == 2


def test_a_class_body_name_is_read_by_what_follows_it_and_never_inside_a_method() -> None:
    found = shapes(
        {
            "pkg.a": """
            def parse(x):
                return x

            def run(x):
                return parse(x)

            class Early:
                def callback(self, x, parse=parse):  # nothing above: the module's parse
                    return parse(x)

            class Loader:
                parse = staticmethod(parse)  # the right-hand side is the module's parse

                def callback(self, x, parse=parse):  # the class's parse
                    return parse(x)

                def load(self, x):
                    return parse(x)  # a method body never sees the class's names

                picked = [parse(x) for x in (parse, 1)]  # only the iterable is the class's
            """
        }
    )

    # run, Early.callback, Loader (twice, from its body), Loader.load: not Loader.callback.
    assert found["pkg.a.parse"]["callers"] == 4


def test_a_class_field_that_is_only_annotated_binds_nothing() -> None:
    def callers(field: str) -> int:
        found = shapes(
            {
                "pkg.a": f"""
                from collections.abc import Callable
                from dataclasses import dataclass

                def parse(x):
                    return x

                def run(x):
                    return parse(x)

                @dataclass
                class Loader:
                    {field}

                    def load(self, x, parser=parse):
                        return parser(x)

                def local(x):
                    parse: Callable  # in a function the annotation alone makes it a local
                    return parse(x)
                """
            }
        )
        return found["pkg.a.parse"]["callers"]

    # An annotation records a type and leaves the name unbound: the default is the module's parse.
    assert callers("parse: Callable") == 2
    assert callers("parse: Callable = str") == 1


def test_a_method_named_above_in_its_class_is_the_one_a_default_means() -> None:
    found = shapes(
        {
            "pkg.a": """
            def _check(x):
                return x

            def run(x):
                return _check(x)

            class Loader:
                def _check(x):
                    return bool(x)

                def load(self, x, check=_check):
                    return check(x)
            """
        }
    )

    assert (found["pkg.a._check"]["callers"], found["pkg.a._check"]["caller"]) == (1, "pkg.a.run")
    assert found["pkg.a.Loader._check"]["caller"] == "pkg.a.Loader.load"


def test_a_name_imported_from_two_places_in_one_scope_names_neither() -> None:
    def callers(first: str, second: str) -> tuple[int, int]:
        found = shapes(
            {
                "pkg.a": "def parse(x):\n    return x\n",
                "pkg.b": "def parse(x):\n    return x\n",
                "pkg.c": f"""
                def load(fast, x):
                    if fast:
                        from {first} import parse
                    else:
                        from {second} import parse
                    return parse(x)
                """,
            }
        )
        return found["pkg.a.parse"]["callers"], found["pkg.b.parse"]["callers"]

    # Which branch runs is not known, and the order they are written in must not decide.
    assert callers("pkg.a", "pkg.b") == callers("pkg.b", "pkg.a") == (0, 0)


def test_a_comprehension_s_variable_hides_the_name_only_inside_it() -> None:
    found = shapes(
        {
            "pkg.a": """
            def parse(x):
                return x

            def other(x):
                return parse(x)

            def run(parsers, x):
                tried = [parse(x) for parse in parsers]  # the loop's parse
                return tried, parse(x)  # the module's parse
            """
        }
    )

    assert found["pkg.a.parse"]["callers"] == 2


def test_a_comprehension_s_first_iterable_is_read_outside_it() -> None:
    found = shapes(
        {
            "pkg.a": """
            def rows():
                return []

            def other():
                return rows()

            def tidy():
                return [rows for rows in rows()]  # the right-hand rows is the function
            """
        }
    )

    assert found["pkg.a.rows"]["callers"] == 2


# --- forwarding and parameters ----------------------------------------------- #
def _function(code: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    node = ast.parse(textwrap.dedent(code)).body[0]
    assert isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    return node


def test_a_function_that_only_passes_its_parameters_on_forwards() -> None:
    assert _shape.forwards(_function("def save(self, row):\n    return self._store.save(row)\n"))
    assert _shape.forwards(_function("def close(self):\n    self._conn.close()\n"))
    assert _shape.forwards(
        _function(
            'async def get(self, *args, **kwargs):\n    """Doc."""\n    return await self._inner.get(*args, **kwargs)\n'
        )
    )
    assert _shape.forwards(_function("def run(a, *, b):\n    return impl(a, b=b)\n"))


def test_a_function_that_adds_something_of_its_own_does_not_forward() -> None:
    for code in (
        "def save(self, row):\n    return self._store.save(row, retries=3)\n",  # a decision
        "def size(self):\n    return len(self._rows)\n",  # not its own parameter
        "def save(self, row):\n    check(row)\n    return self._store.save(row)\n",  # two steps
        "def name(self):\n    return self._name\n",  # no call at all
        "def norm(raw):\n    return raw.decode().strip().casefold()\n",  # three steps
        'def head_sha(repo):\n    return _git(repo, "rev-parse", "HEAD").strip()\n',  # works on a result
        "def __init__(self, a):\n    super().__init__(a)\n",  # the receiver is computed
        "def todo(self):\n    raise NotImplementedError\n",
    ):
        assert not _shape.forwards(_function(code)), code


def test_parameters_count_what_a_caller_can_pass() -> None:
    method = _function("def f(self, a, b=1, *args, c, d=2, **kwargs):\n    pass\n")

    assert _shape.parameters(method, method=True) == 6  # a, b, *args, c, d, **kwargs
    assert _shape.parameters(method) == 7  # a plain function named its first parameter self
    assert _shape.parameters(_function("def g():\n    pass\n")) == 0


def test_every_function_carries_its_line_and_a_second_definition_its_own_row() -> None:
    parsed = {
        "pkg.a": (
            ast.parse("def f(a):\n    return a\n\n\ndef f(a, b):\n    return impl(a, b)\n"),
            False,
        )
    }

    first, second = _shape.function_shapes(parsed)["pkg.a.f"]

    assert (first["line"], first["params"]) == (1, 1)
    assert (second["line"], second["params"], second.get("forwards")) == (5, 2, True)
    assert "forwards" not in first


# --- modules and totals ------------------------------------------------------- #
def test_importers_lists_who_imports_each_module() -> None:
    edges = [
        ("pkg.a", "pkg.util"),
        ("pkg.b", "pkg.util"),
        ("pkg.a", "pkg.only"),
        ("pkg.x", "pkg.x"),
    ]

    assert _shape.importers(edges) == {"pkg.only": ["pkg.a"], "pkg.util": ["pkg.a", "pkg.b"]}


def test_the_summary_totals_what_the_rows_say() -> None:
    functions = {
        "pkg.a.run": {"params": 2, "callers": 0},
        "pkg.a._one": {"params": 5, "callers": 1, "caller": "pkg.a.run"},
        "pkg.a.Store.save": {"params": 5, "forwards": True},  # not judged
    }
    modules = {"pkg.a": {"importers": 1, "importer": "pkg"}, "pkg": {"importers": 0}}

    assert _shape.summary(functions, modules) == {
        "forwarding_functions": 1,
        "functions_judged": 2,
        "max_parameters": 5,
        "max_parameters_function": "pkg.a.Store.save",
        "single_caller_functions": 1,
        "single_importer_modules": 1,
    }
    assert _shape.summary({}, {})["max_parameters_function"] == ""
