"""Unit tests for the kit's cross-module private-access scanner (seams metrics)."""

from __future__ import annotations

import ast
import textwrap
from collections import Counter

import pytest
from tests.guardrail import _private_access as pa

INTERNAL = {"pkg", "pkg.a", "pkg.b", "pkg._util", "pkg.server", "pkg.sub", "pkg.sub.deep"}


def scan(source: str, module: str | None = "pkg.a", **kwargs) -> Counter[str]:
    return pa.scan_tree(ast.parse(textwrap.dedent(source)), INTERNAL, module=module, **kwargs)


# --- L1: private imports ---------------------------------------------------- #
def test_private_symbol_import_counts() -> None:
    hits = scan("from pkg.b import _helper\n")

    assert hits == Counter({"pkg.b._helper": 1})


def test_public_symbol_import_does_not_count() -> None:
    assert scan("from pkg.b import helper\n") == Counter()


def test_private_import_from_own_module_is_exempt() -> None:
    assert scan("from pkg.b import _helper\n", module="pkg.b") == Counter()


def test_relative_private_import_resolves() -> None:
    hits = scan("from ._util import _secret\n")

    assert hits == Counter({"pkg._util._secret": 1})


def test_private_module_import_counts() -> None:
    hits = scan("from pkg import _util\n")

    assert hits == Counter({"pkg._util": 1})


def test_relative_import_in_package_init_resolves_to_own_package() -> None:
    hits = scan("from . import _util\n", module="pkg", is_package=True)

    assert hits == Counter({"pkg._util": 1})


def test_dunder_import_does_not_count() -> None:
    assert scan("from pkg.b import __version__\n") == Counter()


def test_external_imports_are_ignored() -> None:
    assert scan("from os.path import _joinrealpath\n") == Counter()


# --- L2: module-attribute access -------------------------------------------- #
def test_module_attr_via_from_import() -> None:
    hits = scan("from pkg import b\nb._helper()\nb._helper()\n")

    assert hits == Counter({"pkg.b._helper": 2})


def test_module_attr_via_plain_import_chain() -> None:
    hits = scan("import pkg.b\npkg.b._helper()\n")

    assert hits == Counter({"pkg.b._helper": 1})


def test_module_attr_via_alias() -> None:
    hits = scan("import pkg.b as bee\nbee._helper()\n")

    assert hits == Counter({"pkg.b._helper": 1})


def test_module_attr_on_own_module_is_exempt() -> None:
    assert scan("import pkg.b\npkg.b._helper()\n", module="pkg.b") == Counter()


def test_public_module_attr_does_not_count() -> None:
    assert scan("from pkg import b\nb.helper()\n") == Counter()


def test_dunder_module_attr_does_not_count() -> None:
    assert scan("from pkg import b\nprint(b.__doc__)\n") == Counter()


def test_external_module_attr_is_ignored() -> None:
    assert scan("import os\nos._exit(1)\n") == Counter()


# --- L3: annotated-instance access ------------------------------------------ #
def test_annotated_param_private_attr_counts() -> None:
    hits = scan(
        """
        from pkg.server import Server

        def go(server: Server) -> None:
            server._emit("x")
        """
    )

    assert hits == Counter({"pkg.server.Server._emit": 1})


def test_type_checking_import_and_string_annotation() -> None:
    hits = scan(
        """
        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            from pkg.server import Server

        def go(server: "Server") -> None:
            server._emit("x")
        """
    )

    assert hits == Counter({"pkg.server.Server._emit": 1})


def test_optional_annotation_still_binds() -> None:
    hits = scan(
        """
        from pkg.server import Server

        def go(server: Server | None) -> None:
            server._config
        """
    )

    assert hits == Counter({"pkg.server.Server._config": 1})


def test_annassign_variable_binds() -> None:
    hits = scan(
        """
        from pkg.server import Server

        srv: Server = make()
        srv._emit("x")
        """
    )

    assert hits == Counter({"pkg.server.Server._emit": 1})


def test_container_annotation_does_not_bind() -> None:
    hits = scan(
        """
        from pkg.server import Server

        def go(servers: list[Server]) -> None:
            servers._x
        """
    )

    assert hits == Counter()


def test_self_access_never_counts() -> None:
    hits = scan(
        """
        from pkg.server import Server

        class Own(Server):
            def go(self) -> None:
                self._emit("x")
        """
    )

    assert hits == Counter()


def test_ambiguous_union_across_modules_does_not_bind() -> None:
    hits = scan(
        """
        from pkg.server import Server
        from pkg.b import Client

        def go(x: Server | Client) -> None:
            x._emit("x")
        """
    )

    assert hits == Counter()


def test_annotations_flag_disables_l3_but_not_imports() -> None:
    hits = scan(
        """
        from pkg.b import _helper
        from pkg.server import Server

        def go(server: Server) -> None:
            server._emit("x")
        """,
        annotations=False,
    )

    assert hits == Counter({"pkg.b._helper": 1})


def test_annotated_class_from_own_module_is_exempt() -> None:
    hits = scan(
        """
        from pkg.server import Server

        def go(server: Server) -> None:
            server._emit("x")
        """,
        module="pkg.server",
    )

    assert hits == Counter()


# --- detail formatting / discovery / dispatch -------------------------------- #
def test_details_sorted_by_count_then_text_with_multiplier() -> None:
    pairs = Counter({("m.a", "m.b._x"): 2, ("m.a", "m.b._a"): 1, ("m.c", "m.b._x"): 2})

    assert pa._details(pairs) == [
        "m.a -> m.b._x (x2)",
        "m.c -> m.b._x (x2)",
        "m.a -> m.b._a",
    ]


def test_details_are_capped() -> None:
    pairs = Counter({(f"m.src{i:03d}", "m.b._x"): 1 for i in range(pa.DETAIL_CAP + 5)})

    assert len(pa._details(pairs)) == pa.DETAIL_CAP


def test_test_file_discovery_excludes_guardrail_kit() -> None:
    files = pa._test_files()

    assert files, "hub's own tests/ should be discovered"
    assert not [f for f in files if "guardrail" in f.parts]


def test_seams_metrics_zeroed_for_non_python(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "LANGUAGE", "cpp")

    assert pa.seams_metrics() == {
        "cross_module_private_refs": 0,
        "cross_module_private_detail": [],
        "cross_module_private_reaches": [],
        "internal_private_refs": 0,
        "internal_private_detail": [],
        "module_errors": [],
        "tests_private_imports": 0,
        "tests_private_detail": [],
        "tests_private_reaches": [],
    }


# --- names are read in their own scope ---------------------------------------- #
REMOTE = """
    def send(client: Server):
        return client._emit()
"""
LOCAL = """
    def store(client: Deep):
        return client._save()
"""


@pytest.mark.parametrize("functions", [REMOTE + LOCAL, LOCAL + REMOTE])
def test_two_functions_reusing_a_parameter_name_keep_their_own_annotations(
    functions: str,
) -> None:
    header = "from pkg.server import Server\nfrom pkg.sub.deep import Deep\n"

    hits = scan(header + textwrap.dedent(functions))

    # One reach into each class, whichever function is written first.
    assert hits == Counter({"pkg.server.Server._emit": 1, "pkg.sub.deep.Deep._save": 1})


@pytest.mark.parametrize("first, second", [("pkg.b", "pkg.sub"), ("pkg.sub", "pkg.b")])
def test_two_functions_importing_under_one_alias_reach_into_different_modules(
    first: str, second: str
) -> None:
    hits = scan(
        f"""
        def one():
            import {first} as m
            return m._x

        def two():
            import {second} as m
            return m._y
        """
    )

    assert hits == Counter({f"{first}._x": 1, f"{second}._y": 1})


def test_a_parameter_or_a_local_variable_hides_the_outer_name() -> None:
    hits = scan(
        """
        import pkg.b as helper
        from pkg.server import Server

        client: Server

        def unannotated(client, helper):
            return client._emit(), helper._x  # two parameters: neither is the module's

        def reassigned():
            client = object()
            return client._emit()

        def outer():
            return client._emit(), helper._x  # the module's own
        """
    )

    assert hits == Counter({"pkg.server.Server._emit": 1, "pkg.b._x": 1})


def test_a_signature_is_read_where_the_function_is_defined() -> None:
    # The parameter reuses the module's name: its annotation still means the module.
    annotated = scan(
        """
        from pkg import b

        def send(b: b.Remote):
            return b._send()
        """
    )
    defaulted = scan(
        """
        from pkg import b

        def send(b=b._default):
            return b
        """
    )
    renamed = scan(
        """
        from pkg import b

        def send(client: b.Remote):
            return client._send()
        """
    )

    assert annotated == renamed == Counter({"pkg.b.Remote._send": 1})
    assert defaulted == Counter({"pkg.b._default": 1})


def test_a_comprehension_s_variable_hides_the_module_only_inside_it() -> None:
    hits = scan(
        """
        from pkg import b

        def fetch(bs):
            ids = [b._id for b in bs]  # the loop's b: some object's own attribute
            keyed = sorted(bs, key=lambda b: b._rank)  # and a lambda's
            return b._fetch(ids, keyed)  # the module's
        """
    )

    assert hits == Counter({"pkg.b._fetch": 1})


def test_a_first_iterable_and_a_lambda_default_are_read_outside_what_they_feed() -> None:
    iterable = scan(
        """
        from pkg import b

        def ids():
            return [b.id for b in b._clients()]  # the right-hand b is the module
        """
    )
    default = scan(
        """
        from pkg import b

        def callback():
            return lambda b=b._default: b._send()  # the default is the module's
        """
    )
    second = scan(
        """
        from pkg import b

        def pairs(rows):
            return [x for b in rows for x in b._items()]  # a later iterable sees the loop's b
        """
    )

    assert iterable == Counter({"pkg.b._clients": 1})
    assert default == Counter({"pkg.b._default": 1})
    assert second == Counter()


# --- a module that spans several files ([seams.modules]) --------------------- #
SEARCH = {"search": ["pkg.sub", "pkg._util"]}  # pkg.sub is a package: it covers pkg.sub.deep


def _split(pairs: dict[tuple[str, str], int], declared: dict) -> tuple[dict, dict]:
    crossing, shared = pa.split_by_declared_module(Counter(pairs), INTERNAL, declared)
    return dict(crossing), dict(shared)


def test_a_private_name_shared_inside_a_declared_module_is_not_a_reach() -> None:
    pairs = {
        ("pkg.sub", "pkg._util._secret"): 2,  # two files of the declared module
        ("pkg.sub.deep", "pkg.sub._Store"): 1,  # the package covers its submodules
        ("pkg.a", "pkg._util._secret"): 1,  # an outsider reaching in still counts
        ("pkg.sub", "pkg.b._helper"): 1,  # the module reaching out still counts
    }

    crossing, shared = _split(pairs, SEARCH)

    assert crossing == {("pkg.a", "pkg._util._secret"): 1, ("pkg.sub", "pkg.b._helper"): 1}
    assert shared == {
        ("search: pkg.sub", "pkg._util._secret"): 2,
        ("search: pkg.sub.deep", "pkg.sub._Store"): 1,
    }


def test_without_a_declaration_every_file_is_a_module_as_before() -> None:
    pairs = {("pkg.sub", "pkg._util._secret"): 2}

    assert _split(pairs, {}) == (pairs, {})
    assert _split(pairs, {"other": ["pkg.a", "pkg.b"]}) == (pairs, {})
    # Two declared modules do not share privates with each other.
    assert _split(pairs, {"one": ["pkg.sub"], "two": ["pkg._util"]}) == (pairs, {})


def test_a_private_module_is_owned_by_itself_and_a_private_attribute_by_its_file() -> None:
    declared = {"util": ["pkg._util", "pkg.a"]}

    # `from pkg import _util` in pkg.a: the target is the private file itself.
    assert _split({("pkg.a", "pkg._util"): 1}, declared)[0] == {}
    # `server._emit` on an annotated instance: owned by pkg.server, which is outside.
    assert _split({("pkg.a", "pkg.server.Server._emit"): 1}, declared)[1] == {}


def test_a_declaration_that_names_no_file_is_reported_not_silently_empty() -> None:
    declared = {"search": ["pkg.sub", "pkg.serch_index"], "broken": "pkg.a"}

    assert pa.declaration_errors(INTERNAL, declared) == [
        "[seams.modules] search: pkg.serch_index matches no source file"
    ]
    assert pa.declaration_errors(INTERNAL, SEARCH) == []
