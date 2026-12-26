"""Unit tests for the drift engine: normalization, adapter matrix, alt paths."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from tests.conftest import apply_core_kit, make_monorepo, make_repo

from guardrail_hub import drift
from guardrail_hub.drift import (
    compare_repo,
    installed_version,
    normalized_ast_dump,
    written_dump,
)
from guardrail_hub.kit import kit_root
from guardrail_hub.models import RepoEntry


def _kitted_repo(tmp_path: Path, **kwargs: bool) -> RepoEntry:
    repo = make_repo(tmp_path)
    apply_core_kit(repo, **kwargs)
    return RepoEntry(name="fixture", path=repo, family="test")


def _statuses(entry: RepoEntry) -> dict[str, str]:
    return {f.path: f.status for f in compare_repo(entry).files}


# ── a checkout that was not compared ───────────────────────────────────


@pytest.mark.parametrize("where", ["nope", "x" * 300], ids=["missing", "cannot be looked at"])
def test_a_checkout_that_is_not_read_is_not_compared(tmp_path: Path, where: str) -> None:
    report = compare_repo(RepoEntry(name="away", path=tmp_path / where, family="test"))

    # Neither a clean kit nor one with every file missing: nothing was compared.
    assert report.unread
    assert not report.clean
    assert report.files == ()


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read any file")
def test_a_config_that_cannot_be_read_is_not_a_repo_with_no_adapter_on(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    config = entry.root / "docs" / "architecture.toml"
    config.chmod(0)
    try:
        report = compare_repo(entry)
    finally:
        config.chmod(0o644)

    assert "architecture.toml" in report.unread
    assert report.files == ()  # no adapter file is called "extra" on a guess


# ── normalization ──────────────────────────────────────────────────────


def test_normalization_ignores_formatting_comments_docstrings() -> None:
    a = '''
def f(x, y):
    """Original docstring."""
    return x + y  # comment


class C:
    """Class doc."""

    def m(self):
        """Method doc."""
        return 1
'''
    b = """
def f(
    x,
    y,
):
    "Rewritten docstring, different quotes."
    return x + y


class C:
    def m(self):
        return 1
"""
    assert normalized_ast_dump(a) == normalized_ast_dump(b)


def test_normalization_catches_logic_change() -> None:
    assert normalized_ast_dump("def f(x):\n    return x + 1\n") != normalized_ast_dump(
        "def f(x):\n    return x + 2\n"
    )


def test_docstring_only_module_normalizes() -> None:
    assert normalized_ast_dump('"""Just a docstring."""\n') == normalized_ast_dump(
        '"""Different docstring."""\n'
    )


def test_explicit_string_concat_folds_to_implicit() -> None:
    implicit = 'LINES = ["start of a long sentence continued", "other"]\n'
    explicit = 'LINES = ["start of a long " + "sentence continued", "other"]\n'
    chained = 'LINES = ["start of a " + "long " + "sentence continued", "other"]\n'

    assert normalized_ast_dump(implicit) == normalized_ast_dump(explicit)
    assert normalized_ast_dump(implicit) == normalized_ast_dump(chained)
    assert normalized_ast_dump(implicit) != normalized_ast_dump(
        'LINES = ["different text entirely", "other"]\n'
    )


# ── compare_repo ───────────────────────────────────────────────────────


def test_pristine_core_application_is_clean(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)

    report = compare_repo(entry)

    assert report.installed_version == "1.0.0"
    assert report.clean
    assert {f.status for f in report.files} == {"same"}
    # adapters are not enabled in the fixture architecture.toml -> not reported
    assert not any(f.role.startswith("adapter-") for f in report.files)


def test_reformatted_and_regenericized_file_is_same(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    target = entry.path / "tests" / "guardrail" / "_common.py"
    source = target.read_text(encoding="utf-8")
    # simulate the 88-width ports: new docstring + an inline comment + reflow
    source = (
        source.replace('"""', '"""REWRITTEN.\n\n', 1) + "\n# trailing comment added by a port\n"
    )
    target.write_text(source, encoding="utf-8")

    assert _statuses(entry)["tests/guardrail/_common.py"] == "same"
    # The same in logic, and the report still says its wording is not the kit's.
    assert compare_repo(entry).written_differently == ("tests/guardrail/_common.py",)


def test_a_pristine_application_is_written_as_the_kit_writes_it(tmp_path: Path) -> None:
    assert compare_repo(_kitted_repo(tmp_path)).written_differently == ()


def test_an_identical_copy_is_not_read_again_for_its_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Most copies are the kit's own text: comparing wording is for the rest.
    entry = _kitted_repo(tmp_path)
    target = entry.path / "tests" / "guardrail" / "_common.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# a remark\n", encoding="utf-8")
    compared: list[str] = []
    dump = drift.written_dump

    def counting(source: str) -> str:
        compared.append(source)
        return dump(source)

    monkeypatch.setattr(drift, "written_dump", counting)

    report = compare_repo(entry)

    assert report.written_differently == ("tests/guardrail/_common.py",)
    assert len(compared) == 2  # that one copy and the kit's file, and no other


WRITTEN = '''
def f(x, y):
    """What f does.

    And why.
    """
    # add them
    return call(x, "one " + "two", y)  # the sum
'''


def test_how_a_file_is_written_does_not_depend_on_its_layout() -> None:
    rewrapped = """
def f(
    x,
    y,
):
        '''What f does.

        And why.
        '''
        #add   them
        return (
            call(
                x,
                'one '
                + 'two',
                y,
            )
        ) # the sum
"""
    assert written_dump(WRITTEN) == written_dump(rewrapped)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("# add them", "# add the two"),
        ("And why.", "And why not."),
        ('"one " + "two"', '"one two"'),
        ('"one " + "two"', '"one " "two"'),
        ("  # the sum", ""),
    ],
)
def test_a_reworded_comment_docstring_or_literal_split_is_written_differently(
    old: str, new: str
) -> None:
    reworded = WRITTEN.replace(old, new)

    assert reworded != WRITTEN
    assert normalized_ast_dump(reworded) == normalized_ast_dump(WRITTEN)
    assert written_dump(reworded) != written_dump(WRITTEN)


def test_logic_edit_differs(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    target = entry.path / "scripts" / "metrics_diff.py"
    target.write_text(
        target.read_text(encoding="utf-8") + "\n\nEXTRA_CONSTANT = 42\n", encoding="utf-8"
    )

    assert _statuses(entry)["scripts/metrics_diff.py"] == "differs"


def test_missing_core_file(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    (entry.path / "tests" / "guardrail" / "_index.py").unlink()

    assert _statuses(entry)["tests/guardrail/_index.py"] == "missing"


def test_unparseable_file_is_error(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    (entry.path / "tests" / "guardrail" / "_index.py").write_text("def broken(:\n")

    assert _statuses(entry)["tests/guardrail/_index.py"] == "error"


def test_layering_contract_alt_path(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path, layering_at_alt=True)

    assert _statuses(entry)["tests/guardrail/test_layering_contract.py"] == "same"


def test_repo_local_addition_is_extra(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    (entry.path / "tests" / "guardrail" / "test_no_stubs.py").write_text("def test_ok(): pass\n")

    report = compare_repo(entry)
    extras = [f for f in report.files if f.status == "extra"]

    assert [f.path for f in extras] == ["tests/guardrail/test_no_stubs.py"]
    assert report.clean  # extras don't dirty the report


def test_adapter_expected_when_configured(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    arch = entry.path / "docs" / "architecture.toml"
    arch.write_text(
        arch.read_text(encoding="utf-8") + '\n[tool_catalog]\ninclude_modules = ["fixture.web"]\n',
        encoding="utf-8",
    )

    statuses = _statuses(entry)

    assert statuses["tests/guardrail/_tool_catalog.py"] == "missing"
    assert statuses["tests/guardrail/test_tool_catalog.py"] == "missing"
    assert "tests/guardrail/_containers.py" not in statuses  # still unconfigured


def test_adapter_file_without_config_is_extra(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    shutil.copyfile(
        kit_root() / "tests/guardrail/_containers.py",
        entry.path / "tests" / "guardrail" / "_containers.py",
    )

    statuses = _statuses(entry)

    assert statuses["tests/guardrail/_containers.py"] == "extra"


def test_pre_hub_repo_version(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    assert installed_version(repo) == "pre-hub"


@pytest.mark.parametrize("content", ["1.7.3\n".encode("utf-16"), b"", b" \n"])
def test_a_version_marker_that_is_blank_or_not_text_is_unreadable_not_pre_hub(
    tmp_path: Path, content: bytes
) -> None:
    repo = make_repo(tmp_path)
    marker = repo / "tests" / "guardrail" / "KIT_VERSION"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(content)

    assert installed_version(repo) == "unreadable"


# ── cpp adapter & monorepo subdir ─────────────────────────────────


def _set_language_cpp(entry: RepoEntry) -> None:
    arch = entry.root / "docs" / "architecture.toml"
    text = arch.read_text(encoding="utf-8").replace(
        'root_package = "fixture"', 'root_package = "fixture"\nlanguage = "cpp"'
    )
    arch.write_text(text, encoding="utf-8")


def test_cpp_adapter_expected_for_cpp_language(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    _set_language_cpp(entry)

    assert _statuses(entry)["tests/guardrail/_cpp_graph.py"] == "missing"

    shutil.copyfile(
        kit_root() / "tests/guardrail/_cpp_graph.py",
        entry.path / "tests" / "guardrail" / "_cpp_graph.py",
    )
    assert _statuses(entry)["tests/guardrail/_cpp_graph.py"] == "same"


def test_cpp_adapter_file_without_cpp_language_is_extra(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    shutil.copyfile(
        kit_root() / "tests/guardrail/_cpp_graph.py",
        entry.path / "tests" / "guardrail" / "_cpp_graph.py",
    )

    assert _statuses(entry)["tests/guardrail/_cpp_graph.py"] == "extra"


def test_subdir_entry_compares_kit_under_subdir(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path, subdir="sub")
    apply_core_kit(repo / "sub")
    entry = RepoEntry(name="mono", path=repo, family="test", subdir="sub")

    report = compare_repo(entry)

    assert report.installed_version == "1.0.0"
    assert all(f.status in ("same", "extra") for f in report.files), [
        (f.path, f.status) for f in report.files if f.status not in ("same", "extra")
    ]


def test_fstring_plus_concat_folds_to_implicit() -> None:
    """+-joined f-string pieces normalize to the canonical single literal."""
    canonical = "x = f\"- Tier subgraphs ({' / '.join(names)}): dependencies must only\"\n"
    split = (
        "x = (\n"
        "    f\"- Tier subgraphs ({' / '.join(names)})\"\n"
        '    + ": dependencies must only"\n'
        ")\n"
    )
    assert normalized_ast_dump(canonical) == normalized_ast_dump(split)


def test_plain_plus_fstring_mix_folds() -> None:
    canonical = 'x = "a " f"{y} b"\n'
    split = 'x = "a " + f"{y}" + " b"\n'
    assert normalized_ast_dump(canonical) == normalized_ast_dump(split)


@pytest.mark.parametrize(
    "damage",
    [b"\n[review\n", b"\n# caf\xe9\n"],
    ids=["an unfinished table header", "a comment that is not UTF-8"],
)
def test_a_config_that_cannot_be_interpreted_does_not_pass_a_drifted_adapter(
    tmp_path: Path, damage: bytes
) -> None:
    entry = _kitted_repo(tmp_path)
    _set_language_cpp(entry)
    adapter = entry.path / "tests" / "guardrail" / "_cpp_graph.py"
    adapter.write_text("def changed():\n    return 1\n", encoding="utf-8")
    assert _statuses(entry)["tests/guardrail/_cpp_graph.py"] == "differs"
    config = entry.root / "docs" / "architecture.toml"

    config.write_bytes(config.read_bytes() + damage)
    report = compare_repo(entry)

    # Read as "no adapter on", the config made the changed adapter an extra
    # and the report clean. What cannot be interpreted is not compared.
    assert "architecture.toml is not valid TOML" in report.unread
    assert not report.clean
    assert report.files == ()


def test_a_kit_file_that_is_not_utf8_is_that_file_s_error(tmp_path: Path) -> None:
    entry = _kitted_repo(tmp_path)
    latin = "# -*- coding: latin-1 -*-\n# caf\xe9\nX = 1\n".encode("latin-1")
    (entry.path / "tests" / "guardrail" / "_index.py").write_bytes(latin)

    statuses = _statuses(entry)

    assert statuses["tests/guardrail/_index.py"] == "error"
    assert statuses["tests/guardrail/_common.py"] == "same"  # the rest is still compared
