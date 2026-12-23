"""Unit tests for the kit's suppression counts: comments and skipped tests."""

from __future__ import annotations

import textwrap
from pathlib import Path

from tests.guardrail import _suppressions as sup


def comments(source: str, language: str = "python") -> dict[str, int]:
    return dict(+sup.comment_counts(textwrap.dedent(source), language))


def skips(source: str, language: str = "python") -> dict[str, int]:
    return dict(+sup.skip_counts(textwrap.dedent(source), language))


# --- comments ---------------------------------------------------------------- #
def test_one_of_everything_is_counted_once() -> None:
    found = comments(
        """
        import yaml  # type: ignore[import-untyped]
        import thing  # pyright: ignore[reportMissingImports]
        from x import *  # noqa: F403
        password = "x"  # nosec B105
        def main() -> None:  # pragma: no cover
            run()
        """
    )

    assert found == {"type_ignores": 2, "lint_suppressions": 2, "no_cover_pragmas": 1}


def test_a_bare_type_ignore_and_one_with_a_code_both_count() -> None:
    found = comments(
        """
        a = f()  # type: ignore
        b = g()  # type: ignore[arg-type, return-value]
        c = h()  #type:ignore
        """
    )

    assert found == {"type_ignores": 3}


def test_a_marker_inside_a_string_is_not_a_comment() -> None:
    found = comments(
        '''
        HELP = "append # noqa to silence it, or # type: ignore"
        DOC = """
        # pragma: no cover
        """
        '''
    )

    assert found == {}


def test_one_comment_can_hold_a_suppression_of_each_kind() -> None:
    found = comments("x = f()  # type: ignore[misc]  # noqa: E501\n")

    assert found == {"type_ignores": 1, "lint_suppressions": 1}


def test_one_line_silenced_for_two_linters_is_one_suppression() -> None:
    found = comments('WORK = "/tmp/x"  # noqa: S108 (operator default)  # nosec B108\n')

    assert found == {"lint_suppressions": 1}


def test_a_rule_switched_off_for_a_whole_file_counts() -> None:
    found = comments(
        """
        # pyright: reportMissingImports=false
        # mypy: ignore-errors
        # ruff: noqa
        # pylint: disable=too-many-locals
        """
    )

    assert found == {"type_ignores": 2, "lint_suppressions": 2}


def test_prose_that_mentions_a_marker_and_layout_directives_do_not_count() -> None:
    found = comments(
        """
        # We avoid type: ignore here by narrowing first.
        # pyright: basic
        table = [1,  2]  # fmt: skip
        x = 1  # the noqa above was removed
        """
    )

    assert found == {}


def test_no_branch_is_a_coverage_exclusion_too() -> None:
    assert comments("if debug:  # pragma: no branch\n    log()\n") == {"no_cover_pragmas": 1}


def test_cpp_counts_the_markers_that_open_a_suppression() -> None:
    found = comments(
        """
        int a = (int)x;  // NOLINT(google-readability-casting)
        // NOLINTNEXTLINE(bugprone-branch-clone)
        if (a) { b(); } else { b(); }
        /* NOLINTBEGIN(misc-unused-parameters) */
        void f(int unused) {}
        // NOLINTEND(misc-unused-parameters)
        void unreachable() { abort(); }  // LCOV_EXCL_LINE
        // GCOVR_EXCL_START
        void debug_only() {}
        // GCOVR_EXCL_STOP
        """,
        "cpp",
    )

    assert found == {"lint_suppressions": 3, "no_cover_pragmas": 2}


def test_cpp_ignores_a_marker_in_a_string_or_in_code() -> None:
    found = comments(
        """
        const char* hint = "add // NOLINT to silence";
        const char* raw = R"x(// NOLINT and /* LCOV_EXCL_LINE */)x";
        int NOLINT_COUNT = 1'000;
        char quote = '"';  // a real comment, with nothing in it
        """,
        "cpp",
    )

    assert found == {}


# --- skipped tests ----------------------------------------------------------- #
def test_an_unconditional_skip_or_xfail_is_a_skipped_test() -> None:
    found = skips(
        """
        import pytest

        @pytest.mark.skip(reason="flaky since the move")
        def test_one(): ...

        @pytest.mark.skip
        def test_two(): ...

        @pytest.mark.xfail(reason="known bug", strict=True)
        def test_three(): ...

        def test_four():
            "Documented, and still switched off."
            pytest.skip("not written yet")

        def test_five():
            assert True
        """
    )

    assert found == {"skipped_tests": 4}


def test_a_skip_that_depends_on_the_run_is_context_not_debt() -> None:
    found = skips(
        """
        import shutil
        import sys
        import pytest

        yaml = pytest.importorskip("yaml")

        @pytest.mark.skipif(sys.platform == "win32", reason="posix only")
        def test_one(): ...

        @pytest.mark.xfail(sys.version_info < (3, 13), reason="needs 3.13")
        def test_two(): ...

        def test_three():
            if not shutil.which("git"):
                pytest.skip("git is not installed")

        def test_four():
            if answer_is_right():
                return
            pytest.xfail("known to side with hearsay")
        """
    )

    assert found == {"conditional_skips": 5}


def test_a_skipped_class_or_module_counts_each_test_it_switches_off() -> None:
    by_class = skips(
        """
        import pytest

        @pytest.mark.skip(reason="rewrite pending")
        class TestOld:
            def test_one(self): ...
            def test_two(self): ...
            def helper(self): ...

        def test_three(): ...
        """
    )
    by_module = skips(
        """
        import pytest

        pytestmark = [pytest.mark.asyncio, pytest.mark.skip(reason="service retired")]

        def test_one(): ...
        def test_two(): ...
        """
    )

    assert by_class == {"skipped_tests": 2}
    assert by_module == {"skipped_tests": 2}


def test_a_skipped_parameter_and_the_unittest_forms_count() -> None:
    found = skips(
        """
        import unittest
        import pytest

        @pytest.mark.parametrize(
            "n",
            [1, pytest.param(2, marks=pytest.mark.skip(reason="slow")), pytest.param(3)],
        )
        def test_n(n): ...

        class Old(unittest.TestCase):
            @unittest.skip("broken")
            def test_one(self): ...

            @unittest.expectedFailure
            def test_two(self): ...

            @unittest.skipIf(True, "sometimes")
            def test_three(self): ...
        """
    )

    assert found == {"skipped_tests": 3, "conditional_skips": 1}


def test_a_skip_marker_built_for_later_use_is_conditional() -> None:
    """A conftest that skips when a key is missing builds the mark and adds it itself."""
    found = skips(
        """
        import pytest

        def pytest_collection_modifyitems(config, items):
            marker = pytest.mark.skip(reason="no API key set")
            for item in items:
                item.add_marker(marker)
        """
    )

    assert found == {"conditional_skips": 1}


def test_a_fixture_under_tests_that_is_not_valid_python_holds_no_skips() -> None:
    """Test data may be broken on purpose; it must not stop the measurement."""
    assert skips("@pytest.mark.skip\ndef test_broken(:\n") == {}


def test_cpp_counts_disabled_tests_and_runtime_skips_apart() -> None:
    found = skips(
        """
        TEST(Version, DISABLED_ReadsTheTag) { EXPECT_TRUE(false); }
        TEST_F(DISABLED_Audio, Plays) {}
        // TEST(Old, DISABLED_Gone) {}
        TEST(Version, FromGit) {
            if (!in_git()) GTEST_SKIP() << "not built from a git checkout";
        }
        """,
        "cpp",
    )

    assert found == {"skipped_tests": 2, "conditional_skips": 1}


# --- the snapshot section ---------------------------------------------------- #
def test_the_section_totals_the_repo_and_names_only_what_holds_something(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sup, "REPO_ROOT", tmp_path)
    clean = tmp_path / "src" / "clean.py"
    noisy = tmp_path / "src" / "noisy.py"
    test = tmp_path / "tests" / "test_noisy.py"
    for path in (clean, noisy, test):
        path.parent.mkdir(parents=True, exist_ok=True)
    clean.write_text("x = 1\n", encoding="utf-8")
    noisy.write_text("import y  # type: ignore\nz = 2  # noqa: E501\n", encoding="utf-8")
    test.write_text(
        "import pytest\n\n@pytest.mark.skip\ndef test_a(): ...\n\ndef test_b(): ...\n",
        encoding="utf-8",
    )

    section = sup.suppression_metrics({"pkg.clean": [clean], "pkg.noisy": [noisy]}, [test])

    assert section == {
        "conditional_skips": 0,
        "lint_suppressions": 1,
        "no_cover_pragmas": 0,
        "skipped_tests": 1,
        "type_ignores": 1,
        "modules": {"pkg.noisy": {"lint_suppressions": 1, "type_ignores": 1}},
        "test_files": {"tests/test_noisy.py": {"skipped_tests": 1}},
    }
