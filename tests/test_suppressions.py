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


def test_a_marker_word_that_is_not_the_directive_does_not_count() -> None:
    found = comments(
        """
        x = 1  # see http://example.test/rules/#noqa for the list
        # pyright: see x=none in the docs
        y = 2  # tracked in issue#type: ignore
        """
    )

    assert found == {}


def test_a_pyright_rule_switched_off_among_other_file_settings_counts() -> None:
    found = comments("# pyright: strict, reportMissingImports=false, reportFoo = none\n")

    assert found == {"type_ignores": 1}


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


def test_cpp_reads_an_unclosed_block_comment_to_the_end_of_the_file() -> None:
    """As a compiler does. Looking for the end again from every later opener
    would take time quadratic in the file, on a tree the hub did not write."""
    text = "int a;  /* NOLINT never closed\nint b;  /* NOLINTNEXTLINE\nint c;  // NOLINT\n"

    assert sup._cpp_comments(text) == [text[text.index("/*") :]]  # one comment, not none
    assert comments(text, "cpp") == {"lint_suppressions": 3}
    assert comments("/* " * 20_000 + "// NOLINT", "cpp") == {"lint_suppressions": 1}
    assert comments('auto s = R"x(' + "/* " * 20_000 + "// NOLINT", "cpp") == {}


def test_cpp_apostrophes_that_open_no_character_literal_hide_nothing() -> None:
    found = comments(
        """
        int big = 1'000'000;  // NOLINT(readability-magic-numbers) it's fine
        char quote = '\\'';  // NOLINT
        char32_t wide = U'\\U0001F600';  // NOLINT
        #error don't build this  // NOLINT
        """,
        "cpp",
    )

    assert found == {"lint_suppressions": 4}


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


def test_a_pytestmark_in_a_class_switches_off_that_class_and_no_other() -> None:
    found = skips(
        """
        import sys
        import pytest

        class TestOffline:
            pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.skip(reason="offline")]

            def test_one(self): ...
            def test_two(self): ...
            def helper(self): ...

            class TestInner:
                def test_three(self): ...

        class TestKnownBug:
            pytestmark: object = pytest.mark.xfail(reason="known bug")

            def test_four(self): ...

        class TestPosix:
            pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="posix only")

            def test_five(self): ...

        class TestRuns:
            def test_six(self): ...

        def test_seven(): ...
        """
    )

    assert found == {"skipped_tests": 4, "conditional_skips": 1}


def test_a_parameter_counts_once_and_not_at_all_in_a_test_that_is_off_already() -> None:
    two_marks = skips(
        """
        import pytest

        @pytest.mark.parametrize(
            "n",
            [
                pytest.param(
                    1, marks=[pytest.mark.skip(reason="slow"), pytest.mark.xfail(reason="wrong")]
                ),
                pytest.param(2, marks=pytest.mark.skip(reason="slower")),
            ],
        )
        def test_m(n): ...
        """
    )
    in_a_skipped_test = skips(
        """
        import pytest

        @pytest.mark.skip(reason="the whole test is being rewritten")
        @pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip(reason="slow"))])
        def test_n(n): ...

        class TestOld:
            pytestmark = pytest.mark.skip(reason="retired")

            @pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.xfail)])
            def test_m(self, n): ...
        """
    )
    in_a_skipped_module = skips(
        """
        import pytest

        pytestmark = pytest.mark.skip(reason="service retired")
        CASES = [pytest.param(1, marks=pytest.mark.skip(reason="slow")), pytest.param(2)]

        @pytest.mark.parametrize("n", CASES)
        def test_n(n): ...
        """
    )

    assert two_marks == {"skipped_tests": 2}
    assert in_a_skipped_test == {"skipped_tests": 2}
    assert in_a_skipped_module == {"skipped_tests": 1}


def test_nothing_written_in_a_test_that_is_off_is_a_further_skip() -> None:
    found = skips(
        """
        import sys
        import unittest
        import pytest

        @pytest.mark.skip(reason="being rewritten")
        @pytest.mark.skipif(sys.platform == "win32", reason="posix only")
        def test_one():
            if not sys.stdout.isatty():
                pytest.skip("needs a terminal")

        class Old(unittest.TestCase):
            def test_two(self):
                self.skipTest("unfinished")
                self.skipTest("and never reached")
        """
    )

    assert found == {"skipped_tests": 2}


def test_a_parameter_kept_outside_a_test_that_is_off_still_counts() -> None:
    """The known overcount: which tests use a shared list is not followed."""
    found = skips(
        """
        import pytest

        CASES = [pytest.param(1, marks=pytest.mark.skip(reason="slow")), pytest.param(2)]

        @pytest.mark.skip(reason="being rewritten")
        @pytest.mark.parametrize("n", CASES)
        def test_n(n): ...
        """
    )

    assert found == {"skipped_tests": 2}


def test_a_unittest_method_that_opens_with_skiptest_never_runs() -> None:
    found = skips(
        """
        import unittest

        class Old(unittest.TestCase):
            def setUp(self):
                self.addCleanup(print)

            def test_one(self):
                self.skipTest("unfinished")

            def test_two(self):
                "Documented, and still switched off."
                self.skipTest("unfinished too")

            def test_three(self):
                if not hasattr(self, "service"):
                    self.skipTest("no service on this machine")

            def test_four(self):
                self.assertTrue(True)
        """
    )

    assert found == {"skipped_tests": 2, "conditional_skips": 1}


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


def test_an_annotated_pytestmark_and_a_module_level_skip_switch_off_every_test() -> None:
    annotated = skips(
        """
        import pytest

        pytestmark: list = [pytest.mark.skip(reason="service retired")]

        def test_one(): ...
        def test_two(): ...
        """
    )
    outright = skips(
        """
        import pytest

        pytest.skip("not ported yet", allow_module_level=True)

        def test_one(): ...
        def test_two(): ...
        """
    )
    guarded = skips(
        """
        import sys
        import pytest

        if sys.platform == "win32":
            pytest.skip("posix only", allow_module_level=True)

        def test_one(): ...
        """
    )

    assert annotated == outright == {"skipped_tests": 2}
    assert guarded == {"conditional_skips": 1}


def test_the_modules_own_names_for_pytest_and_its_skips_are_followed() -> None:
    renamed = skips(
        """
        import pytest as pt

        @pt.mark.skip(reason="later")
        def test_one(): ...

        def test_two():
            pt.skip("later")
        """
    )
    imported = skips(
        """
        from pytest import mark, skip
        from unittest import expectedFailure as known_bug

        @mark.skip
        def test_one(): ...

        def test_two():
            skip("later")

        @known_bug
        def test_three(): ...
        """
    )
    aliased = skips(
        """
        import pytest

        off = pytest.mark.skip

        @off(reason="later")
        def test_one(): ...

        @off
        def test_two(): ...
        """
    )

    assert renamed == {"skipped_tests": 2}
    assert imported == {"skipped_tests": 3}
    assert aliased == {"skipped_tests": 2}  # and the alias itself is not a skip


def test_the_check_for_whether_a_file_is_worth_parsing_stays_on_one_line() -> None:
    """Whitespace that ran over line ends made it quadratic in a file's blank lines."""
    assert sup._SKIP_HINT.search("\n\n    from pytest import skip\n")
    assert not sup._SKIP_HINT.search("from\npytest import skip\n")
    assert skips("\n" * 200_000 + "x = 1\n") == {}


def test_a_mark_built_by_a_call_and_kept_under_a_name_counts_once_where_it_is_built() -> None:
    """A known limit: the uses are not followed, so two tests switched off read
    as one skip that depends on the run."""
    found = skips(
        """
        import pytest

        later = pytest.mark.skip(reason="later")

        @later
        def test_one(): ...

        @later
        def test_two(): ...
        """
    )

    assert found == {"conditional_skips": 1}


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
        "unreadable_files": 0,
        "modules": {"pkg.noisy": {"lint_suppressions": 1, "type_ignores": 1}},
        "test_files": {"tests/test_noisy.py": {"skipped_tests": 1}},
    }


UNREADABLE = {
    "never_closed.py": b'pytest.skip()  # noqa\n"""never closed  # type: ignore\n',
    "bad_dedent.py": b"def f():\n        pytest.skip()  # noqa\n    y = 2\n",
    "nul_byte.py": b"import pytest  # noqa\x00\npytest.skip()\n",
    "latin_1.py": b"x = 1  # noqa caf\xe9 pytest.skip()\n",
}


def test_a_file_whose_markers_cannot_be_read_is_counted_apart_and_stops_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    """Not UTF-8, or not Python a tokenizer or parser accepts: in the source and
    in the tests. The figures are then partial and say so; the tree still measures."""
    monkeypatch.setattr(sup, "REPO_ROOT", tmp_path)
    good = tmp_path / "src" / "good.py"
    test = tmp_path / "tests" / "test_good.py"
    odd_sources, odd_tests = [], []
    for name, content in UNREADABLE.items():
        for folder, found in (("src", odd_sources), ("tests", odd_tests)):
            path = tmp_path / folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            found.append(path)
    good.write_text("z = 2  # noqa: E501\n", encoding="utf-8")
    test.write_text("import pytest\n\n@pytest.mark.skip\ndef test_a(): ...\n", encoding="utf-8")
    modules = {"pkg.good": [good]} | {f"pkg.{p.stem}": [p] for p in odd_sources}

    section = sup.suppression_metrics(modules, [test, *odd_tests])

    assert section["unreadable_files"] == len(odd_sources) + len(odd_tests) == 8
    assert (section["lint_suppressions"], section["skipped_tests"]) == (1, 1)
    assert section["modules"] == {"pkg.good": {"lint_suppressions": 1}}
    assert section["test_files"] == {"tests/test_good.py": {"skipped_tests": 1}}
