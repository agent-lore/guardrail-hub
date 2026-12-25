"""Architecture decision records that name a file: what counts as naming it,
what is quoted, and that they are read from the commit and never trusted."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import commit_files, git, make_measurable_repo

from guardrail_hub import adrs
from guardrail_hub.config import HubConfig, ServerConfig
from guardrail_hub.models import RepoEntry
from guardrail_hub.store import RepoStore

EDGES = "src/shop/lcma/edge_store.py"
TIP: dict[str, Any] = {
    "modules": {
        "shop.lcma.edge_store": {"path": EDGES},
        "shop.lcma": {"path": "src/shop/lcma/__init__.py"},
        "shop.store": {"path": "src/shop/store.py"},
        "shop.cli.config": {"path": "src/shop/cli/config.py"},
        "shop.web.config": {"path": "src/shop/web/config.py"},
    },
    "functions": {
        "shop.lcma.edge_store.EdgeStore.upsert": {"module": "shop.lcma.edge_store"},
        "shop.lcma.edge_store.Rows.add": {"module": "shop.lcma.edge_store"},
        "shop.lcma.edge_store.open_store": {"module": "shop.lcma.edge_store"},
        "shop.store.Rows.add": {"module": "shop.store"},
        "shop.store.Store.save": {"module": "shop.store"},
        "shop.cli.config.CliConfig.load": {"module": "shop.cli.config"},
    },
}


def _terms(module: str = "shop.lcma.edge_store") -> adrs.Terms:
    return adrs.terms(TIP, module, [TIP["modules"][module]["path"]])


def _record(text: str, module: str = "shop.lcma.edge_store") -> adrs.Record | None:
    return adrs.read_record("docs/adr/0001-edges.md", text, _terms(module))


# ── What names a module ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("written", "kind"),
    [
        ("`src/shop/lcma/edge_store.py` owns the rows", "path"),
        ("moved out of lcma/edge_store.py last year", "path"),
        ("see repo/src/shop/lcma/edge_store.py:40", "path"),
        ("`shop.lcma.edge_store` is the only writer", "module"),
        ("call shop.lcma.edge_store.EdgeStore.upsert() instead", "module"),
        ("`edge_store.py` gains a method.", "file name"),
        ("`EdgeStore` hides the database", "class"),
        ("`EdgeStore.upsert()` takes one row", "class"),
        ("an EdgeStore-backed projection", "class"),
        ("the edge_store seam", "name"),
    ],
)
def test_a_record_names_a_module_by_its_path_its_names_or_a_class_it_defines(
    written: str, kind: str
) -> None:
    record = _record(f"# Edges\n\n{written}\n")

    assert record is not None
    assert [(m.line, m.kind) for m in record.mentions] == [(3, kind)]


@pytest.mark.parametrize(
    "written",
    [
        "the store keeps every edge",  # a plain word, though a module is called that
        "src/shop/other/edge_store.py is unrelated",  # another file of the same name
        "shop.lcma.edges is a different module",
        "`Rows` are appended",  # a one-word class, and another module defines it too
        "edge_storage is planned",
        "`Other.EdgeStore` is someone else's",  # the class does not lead
        "",
    ],
)
def test_prose_and_other_files_do_not_name_it(written: str) -> None:
    assert _record(f"# Edges\n\n{written}\n") is None


def test_a_dotted_name_belongs_to_the_longest_module_it_starts_with() -> None:
    text = "# Packages\n\n`shop.lcma.edge_store.EdgeStore` and `shop.lcma.notes`\n"

    package = _record(text, "shop.lcma")

    # shop.lcma.notes is no module of its own, so the package it sits in owns it;
    # shop.lcma.edge_store.EdgeStore is the submodule's.
    assert package is not None
    assert dict(package.matched) == {"module": 1}
    assert _record("# Packages\n\n`shop.lcma.edge_store.EdgeStore`\n", "shop.lcma") is None


class _Counted(frozenset[str]):
    """A set of module names that counts how often it is asked."""

    asked = 0

    def __contains__(self, name: object) -> bool:
        type(self).asked += 1
        return super().__contains__(name)


def test_a_long_run_of_dots_costs_no_more_than_a_module_name_is_deep() -> None:
    """The text is the repo's: one line can be a hundred thousand dotted parts,
    and looking for the module that owns it must not grow with that."""
    wanted = _terms()
    counted = dataclasses.replace(wanted, modules=_Counted(wanted.modules))
    line = ".".join("a" for _ in range(100_000)) + " and shop.lcma.edge_store.x" + ".y" * 100_000

    record = adrs.read_record("docs/adr/0001-edges.md", f"# Dots\n\n{line}\n", counted)

    assert wanted.depth == 3
    assert record is not None and dict(record.matched) == {"module": 1}
    assert _Counted.asked <= 2 * wanted.depth


def test_a_camel_case_function_with_an_inner_one_is_not_a_class() -> None:
    tip = {
        "modules": {"shop.legacy": {"path": "src/shop/legacy.py"}},
        "functions": {"shop.legacy.parseRow.inner": {"module": "shop.legacy"}},
    }

    assert adrs.terms(tip, "shop.legacy", ["src/shop/legacy.py"]).classes == frozenset()


def test_a_file_name_two_modules_share_names_neither() -> None:
    text = "# Settings\n\n`config.py` reads the environment; `CliConfig` wraps it\n"

    cli = _record(text, "shop.cli.config")

    assert cli is not None
    assert dict(cli.matched) == {"class": 1}  # the class is its own, the file name is not
    assert _record(text, "shop.web.config") is None


PARALLEL = {
    "modules": {
        "shop.admin.api.config": {"path": "src/shop/admin/api/config.py"},
        "shop.public.api.config": {"path": "src/shop/public/api/config.py"},
        "shop.util": {"path": "src/shop/util.py"},
        "vendored.util": {"path": "vendor/src/shop/util.py"},
    }
}


@pytest.mark.parametrize(
    ("written", "names"),
    [
        # The end of two files' paths names neither of them.
        ("api/config.py", []),
        ("admin/api/config.py", ["shop.admin.api.config"]),
        ("src/shop/public/api/config.py", ["shop.public.api.config"]),
        ("checkout/src/shop/admin/api/config.py", ["shop.admin.api.config"]),
        # One file's whole path is the end of another's: each is named in full.
        ("src/shop/util.py", ["shop.util"]),
        ("vendor/src/shop/util.py", ["vendored.util"]),
        ("checkout/vendor/src/shop/util.py", ["vendored.util"]),
        ("shop/util.py", []),
    ],
)
def test_a_written_path_names_the_one_file_it_can_only_be(written: str, names: list[str]) -> None:
    named = [
        module
        for module, row in PARALLEL["modules"].items()
        if adrs.terms(PARALLEL, module, [row["path"]]).kind(written)
    ]

    assert named == names


def _cpp(module: str, folder: str) -> dict[str, Any]:
    """A C++ module as the measurement shows it: the source is its path, and
    its functions list the header beside it."""
    source, header = f"src/{folder}/api/config.cpp", f"src/{folder}/api/config.h"
    return {
        "modules": {module: {"path": source}},
        "functions": {f"{module}.load": {"module": module, "paths": [source, header]}},
    }


TWO_HEADERS: dict[str, Any] = {
    part: _cpp("app/api/config", "app")[part] | _cpp("core/api/config", "core")[part]
    for part in ("modules", "functions")
}


@pytest.mark.parametrize(
    ("written", "names"),
    [
        # A header two modules could both mean names neither, as for a source.
        ("api/config.h", []),
        ("config.h", []),
        ("api/config.cpp", []),
        ("core/api/config.h", ["core/api/config"]),
        ("src/app/api/config.h", ["app/api/config"]),
    ],
)
def test_a_header_two_modules_share_the_end_of_names_neither(
    written: str, names: list[str]
) -> None:
    named = []
    for module, row in TWO_HEADERS["modules"].items():
        files = [row["path"], row["path"].removesuffix(".cpp") + ".h"]
        if adrs.terms(TWO_HEADERS, module, files).kind(written):
            named.append(module)

    assert named == names


APP, CORE_CPP = "app/api/config", "core/api/config"
# App only declares constants: it has no function to list its files.
CONSTANTS_ONLY: dict[str, Any] = {
    "modules": TWO_HEADERS["modules"],
    "functions": {
        name: row for name, row in TWO_HEADERS["functions"].items() if "app/" not in name
    },
}
# App has functions, and they list a source and no header.
NO_APP_HEADER: dict[str, Any] = {
    "modules": TWO_HEADERS["modules"],
    "functions": TWO_HEADERS["functions"]
    | {f"{APP}.load": {"module": APP, "paths": ["src/app/api/config.cpp"]}},
}
BOTH_IN_THE_COMMIT = ["src/app/api/config.cpp", "src/app/api/config.h", "src/core/api/config.cpp"]


def _named(tip: dict[str, Any], written: str, sources: Sequence[str] = ()) -> list[str]:
    """The modules of ``tip`` a written path names, each asked by its own source."""
    paths = {module: [row["path"]] for module, row in tip["modules"].items()}
    return [m for m, files in paths.items() if adrs.terms(tip, m, files, sources).kind(written)]


@pytest.mark.parametrize("written", ["api/config.h", "config.h"])
def test_a_header_only_one_module_has_names_that_module(written: str) -> None:
    # The other module's files are known, and no header is among them: none is
    # made up for it.
    assert _named(NO_APP_HEADER, written) == [CORE_CPP]
    # Nor for a module with no functions, when the commit has no such file.
    assert _named(CONSTANTS_ONLY, written, ["src/app/api/config.cpp"]) == [CORE_CPP]


@pytest.mark.parametrize(
    ("written", "names"),
    [
        ("api/config.h", []),  # both headers are in the commit: it could be either
        ("config.h", []),
        ("core/api/config.h", [CORE_CPP]),
        # The header of a module with no functions is its file all the same.
        ("src/app/api/config.h", [APP]),
        ("app/api/config.h", [APP]),
    ],
)
def test_a_module_with_no_functions_has_the_files_the_commit_holds_for_it(
    written: str, names: list[str]
) -> None:
    assert _named(CONSTANTS_ONLY, written, BOTH_IN_THE_COMMIT) == names


@pytest.mark.parametrize("subdir", ["", "kit"])
def test_the_commits_c_and_cpp_files_are_read_with_its_records(tmp_path: Path, subdir: str) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    inside = f"{subdir}/" if subdir else ""
    files = {
        "src/app/config.cpp": "int limit = 3;\n",
        "src/app/config.h": "extern int limit;\n",
        "src/café/config.hpp": "extern int size;\n",  # git quotes such a name unless asked not to
        "src/app/notes.md": "not a source\n",
        "src/app/cpp": "a file called after a suffix\n",
    }
    commit_files(repo, {inside + path: text for path, text in files.items()})

    found = adrs.read(_entry(repo, subdir), _head(repo))

    assert found.sources == {"src/app/config.cpp", "src/app/config.h", "src/café/config.hpp"}


def test_a_record_naming_the_header_of_a_module_with_no_functions_is_found(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    record = "# Limits\n\nThe limits live in `app/api/config.h`.\n"
    sources = dict.fromkeys(BOTH_IN_THE_COMMIT, "// constants\n")
    commit_files(repo, {**sources, "docs/adr/0001-limits.md": record}, "constants and a record")
    store, entry = _store(repo)

    app = store.decision_records(
        entry, _head(repo), CONSTANTS_ONLY, APP, ["src/app/api/config.cpp"]
    )
    core = store.decision_records(
        entry, _head(repo), CONSTANTS_ONLY, CORE_CPP, ["src/core/api/config.cpp"]
    )

    assert (app.state, core.state) == ("found", "none")
    assert [(m.kind) for m in app.records[0].mentions] == ["path"]


def test_a_package_is_not_named_by_its_init_file() -> None:
    assert _record("# Packages\n\nevery `__init__.py` stays empty\n", "shop.lcma") is None


# ── What is quoted ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("head", "status"),
    [
        ("---\nstatus: accepted\n---\n\n# Edges\n", "accepted"),
        ("# Edges\n\n- **Status:** Accepted (shipped in #94)\n", "Accepted (shipped in #94)"),
        ("# Edges\n\n## Status\n\nSuperseded by ADR 0009\n", "Superseded by ADR 0009"),
        ("# Edges\n\nNo word on where it stands.\n", ""),
    ],
)
def test_the_status_is_read_in_the_forms_records_state_it(head: str, status: str) -> None:
    record = _record(head + "\n`EdgeStore` stays.\n")

    assert record is not None
    assert (record.title, record.status) == ("Edges", status)


def test_a_record_without_a_title_is_called_by_its_file_name() -> None:
    record = _record("`EdgeStore` stays.\n")

    assert record is not None
    assert record.title == "0001-edges.md"


def test_only_the_strongest_lines_are_quoted_and_the_rest_are_counted() -> None:
    weak = "".join(f"`EdgeStore` again, {n}\n" for n in range(adrs.LINES_SHOWN + 2))
    record = _record("# Edges\n\n" + weak + "and `lcma/edge_store.py` itself\n")

    assert record is not None
    assert len(record.mentions) == adrs.LINES_SHOWN
    assert record.more_lines == 3
    assert record.mentions[-1].kind == "path"  # kept though it comes last
    assert [m.line for m in record.mentions] == sorted(m.line for m in record.mentions)
    assert dict(record.matched) == {"path": 1, "class": adrs.LINES_SHOWN + 2}


def test_a_quoted_line_is_flat_and_cut_to_length() -> None:
    record = _record("# Edges\n\n`EdgeStore`\x1b[31m\tand " + "x" * 600 + "\n")

    assert record is not None
    (mention,) = record.mentions
    assert len(mention.text) == adrs.LINE_SHOWN
    assert mention.text.startswith("`EdgeStore` [31m and xxx")
    assert mention.text.endswith("…")


def test_a_line_cut_to_length_keeps_what_matched_in_it() -> None:
    line = "intro " * 60 + "then `shop.lcma.edge_store` decides it and " + "tail " * 60
    record = _record("# Edges\n\n" + line + "\n")

    assert record is not None
    (mention,) = record.mentions
    assert (mention.kind, len(mention.text) <= adrs.LINE_SHOWN) == ("module", True)
    assert "intro then `shop.lcma.edge_store` decides it and tail" in mention.text
    assert mention.text.startswith("…intro") and mention.text.endswith("…")


@pytest.mark.parametrize(
    ("commit", "ends"),
    [
        # The link starts well inside the quote and the file it names ends past it.
        ("4f2a9c1e" * 5, "/src/shop/lcma/edge_store.py) for the rows, and tail"),
        # A link longer than a whole quote: its end is what tells the file.
        ("4f2a9c1e" * 40, "4f2a9c1e/src/shop/lcma/edge_store.py"),
    ],
)
def test_a_long_link_is_quoted_with_the_file_it_ends_in(commit: str, ends: str) -> None:
    link = f"https://github.com/example/shop/blob/{commit}/src/shop/lcma/edge_store.py"
    line = "why " * 33 + f"see [the store]({link}) for the rows, and " + "tail " * 20
    record = _record("# Edges\n\n" + line + "\n")

    assert record is not None
    (mention,) = record.mentions
    assert (mention.kind, len(mention.text) <= adrs.LINE_SHOWN) == ("path", True)
    assert ends in mention.text


# ── Which records are listed ───────────────────────────────────────────


def test_a_record_whose_title_names_the_module_comes_first() -> None:
    texts = {
        "docs/adr/0001-paths.md": "# Layout\n\n`lcma/edge_store.py` and `EdgeStore`\n",
        "docs/adr/0002-edges.md": "# EdgeStore hides the database\n\nIt does.\n",
        "docs/adr/0003-other.md": "# Billing\n\nNothing about edges.\n",
    }

    found = adrs.select(adrs.Library(texts), _terms())

    assert found.state == "found"
    assert [r.path for r in found.records] == ["docs/adr/0002-edges.md", "docs/adr/0001-paths.md"]
    assert (found.read, found.more) == (3, 0)


def test_more_records_than_are_listed_are_counted() -> None:
    texts = {
        f"docs/adr/{n:04}-edges.md": "# Edges\n\n`EdgeStore`\n"
        for n in range(adrs.RECORDS_SHOWN + 2)
    }

    found = adrs.select(adrs.Library(texts), _terms())

    assert len(found.records) == adrs.RECORDS_SHOWN
    assert found.more == 2


def test_no_records_at_all_is_not_the_same_as_none_naming_the_file() -> None:
    kept = adrs.select(adrs.Library({"docs/adr/0001-billing.md": "# Billing\n"}), _terms())

    assert adrs.select(adrs.Library({}), _terms()).state == "absent"
    assert (kept.state, kept.read) == ("none", 1)
    assert (
        "keeps no decision records" in adrs.payload(adrs.select(adrs.Library({}), _terms()))["note"]
    )
    assert "none names this file" in adrs.payload(kept)["note"]


def test_the_answer_carries_the_records_as_data() -> None:
    texts = {"docs/adr/0001-edges.md": "---\nstatus: accepted\n---\n# Edges\n\n`EdgeStore`\n"}

    answer = adrs.payload(adrs.select(adrs.Library(texts), _terms()))

    assert answer["state"] == "found"
    assert answer["directory"] == "docs/adr/"
    assert answer["records"] == [
        {
            "path": "docs/adr/0001-edges.md",
            "title": "Edges",
            "status": "accepted",
            "in_title": False,
            "matched": {"class": 1},
            "lines": [{"line": 6, "kind": "class", "text": "`EdgeStore`"}],
            "more_lines": 0,
        }
    ]
    assert "not that it rules on it" in answer["note"]


# ── Read from the repo, at the commit ──────────────────────────────────

CORE = "src/mini/core.py"
API = "src/mini/api.py"
RECORD = "docs/adr/0001-doubling.md"
ABOUT_CORE = "---\nstatus: accepted\n---\n\n# Doubling stays in one place\n\n`mini.core` owns it.\n"


def _entry(repo: Path, subdir: str = "") -> RepoEntry:
    return RepoEntry(name="mini", path=repo, family="test", subdir=subdir)


def _tip(module_paths: dict[str, str]) -> dict[str, Any]:
    return {"modules": {name: {"path": path} for name, path in module_paths.items()}}


MINI = _tip({"mini.core": CORE, "mini.api": API})


def _head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def _store(repo: Path, subdir: str = "") -> tuple[RepoStore, RepoEntry]:
    entry = _entry(repo, subdir)
    return RepoStore(HubConfig(repos=(entry,), server=ServerConfig())), entry


def _find(repo: Path, sha: str = "", module: str = "mini.core", subdir: str = "") -> adrs.Records:
    """The records naming ``module`` at ``sha`` (the head), asked of a fresh store."""
    store, entry = _store(repo, subdir)
    path = MINI["modules"][module]["path"]
    return store.decision_records(entry, sha or _head(repo), MINI, module, [path])


def test_a_record_naming_a_module_is_listed_for_its_file_and_not_for_another(
    tmp_path: Path,
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {RECORD: ABOUT_CORE}, "record a decision")

    core = _find(repo)
    api = _find(repo, module="mini.api")

    (record,) = core.records
    assert (record.path, record.title, record.status) == (
        RECORD,
        "Doubling stays in one place",
        "accepted",
    )
    assert [(m.line, m.kind, m.text) for m in record.mentions] == [
        (7, "module", "`mini.core` owns it.")
    ]
    assert (api.state, api.records, api.read) == ("none", (), 1)


def test_a_repo_that_keeps_no_records_says_so(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)

    found = _find(repo)

    assert found.state == "absent"


def test_records_are_read_at_the_commit_not_from_the_working_tree(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    before = _head(repo)
    commit_files(repo, {RECORD: ABOUT_CORE}, "record a decision")
    after = _head(repo)
    (repo / "docs" / "adr" / "0002-uncommitted.md").write_text("# Draft\n\n`mini.core`\n")
    (repo / RECORD).unlink()

    then = _find(repo, before)
    now = _find(repo, after)

    assert then.state == "absent"
    assert [r.path for r in now.records] == [RECORD]


def test_only_markdown_directly_under_the_directory_is_a_record(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    files = {
        "docs/adr/notes.txt": "`mini.core`\n",
        "docs/adr/drafts/0009-later.md": "# Later\n\n`mini.core`\n",
        "docs/adr/0001-billing.md": "# Billing\n",
    }
    commit_files(repo, files, "records and other files")

    found = _find(repo)

    assert (found.state, found.read) == ("none", 1)


def test_a_monorepo_instance_reads_its_own_records(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    files = {
        "server/" + RECORD: ABOUT_CORE,
        "docs/adr/0001-root.md": "# The other project\n\n`mini.core`\n",
    }
    commit_files(repo, files, "records in two projects")

    found = _find(repo, subdir="server")

    assert [r.path for r in found.records] == [RECORD]  # as get_source takes it
    assert found.read == 1


def test_an_oversized_record_is_left_unread_and_said_so(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    huge = "# Huge\n\n`mini.core`\n" + "x" * adrs.MAX_BYTES
    commit_files(repo, {RECORD: ABOUT_CORE, "docs/adr/0002-huge.md": huge}, "two records")

    found = _find(repo)

    assert [r.path for r in found.records] == [RECORD]
    assert (found.read, found.unread) == (1, 1)
    assert "1 left unread" in adrs.payload(found)["note"]


def test_only_the_newest_records_of_a_very_long_list_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adrs, "RECORDS_READ", 2)
    repo, _ = make_measurable_repo(tmp_path)
    # Unpadded numbers: by name alone 10 would sort before 9, and README after both.
    names = ("8-core.md", "9-core.md", "10-core.md", "README.md")
    files = {f"docs/adr/{name}": f"# Record {name}\n\n`mini.core`\n" for name in names}
    commit_files(repo, files, "four records")

    found = _find(repo)

    assert sorted(r.title for r in found.records) == ["Record 10-core.md", "Record 9-core.md"]
    assert (found.read, found.unread) == (2, 2)


def test_the_records_kept_for_a_commit_fit_a_total_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "# Record\n\n`mini.core`\n"
    monkeypatch.setattr(adrs, "LIBRARY_BYTES", 2 * len(text))
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {f"docs/adr/000{n}-core.md": text for n in (1, 2, 3)}, "three records")

    found = _find(repo)

    assert [r.path for r in found.records] == ["docs/adr/0002-core.md", "docs/adr/0003-core.md"]
    assert (found.read, found.unread) == (2, 1)


def test_a_symbolic_link_is_not_read_as_a_record(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {RECORD: ABOUT_CORE, "notes/mini.core.md": "# Elsewhere\n"}, "a record")
    (repo / "docs" / "adr" / "0002-link.md").symlink_to("../../notes/mini.core.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a link among the records", "--no-verify")

    found = _find(repo)

    # The link's content is its target, a path that happens to name the module.
    assert [r.path for r in found.records] == [RECORD]
    assert (found.read, found.unread) == (1, 1)


def test_a_commit_s_records_are_read_once_and_then_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {RECORD: ABOUT_CORE}, "record a decision")
    first = _head(repo)
    store, entry = _store(repo)
    asked: list[str] = []
    read = adrs.read
    monkeypatch.setattr(adrs, "read", lambda entry, sha: asked.append(sha) or read(entry, sha))

    core = store.decision_records(entry, first, MINI, "mini.core", [CORE])
    api = store.decision_records(entry, first, MINI, "mini.api", [API])
    commit_files(repo, {"docs/adr/0002-api.md": "# Api\n\n`mini.api`\n"}, "another")
    later = store.decision_records(entry, _head(repo), MINI, "mini.api", [API])

    assert (core.state, api.state, later.state) == ("found", "none", "found")
    assert asked == [first, _head(repo)]  # the second question read nothing


def test_a_kept_read_costs_no_git_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {RECORD: ABOUT_CORE}, "record a decision")
    store, entry = _store(repo)
    head = _head(repo)
    store.decision_records(entry, head, MINI, "mini.core", [CORE])

    def no_git(*args: object, **kwargs: object) -> None:
        raise AssertionError("git was run for a commit already read")

    monkeypatch.setattr("guardrail_hub.gitio.subprocess.run", no_git)

    again = store.decision_records(entry, head, MINI, "mini.core", [CORE])

    assert [r.path for r in again.records] == [RECORD]


def test_an_unreadable_repo_is_asked_again_next_time(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {RECORD: ABOUT_CORE}, "record a decision")
    store, entry = _store(repo)

    failed = store.decision_records(entry, "0" * 40, MINI, "mini.core", [CORE])
    found = store.decision_records(entry, _head(repo), MINI, "mini.core", [CORE])

    assert (failed.state, found.state) == ("unreadable", "found")


def test_a_record_that_is_not_utf8_is_left_unread_and_said_so(tmp_path: Path) -> None:
    # `get_source` refuses a file that is not UTF-8, so a record listed from
    # one would be a path nobody can open.
    repo, _ = make_measurable_repo(tmp_path)
    path = repo / "docs" / "adr" / "0001-binary.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"# Bin\xff\xfe\n\n`mini.core` \x00 here\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a record that is not utf-8", "--no-verify")

    found = _find(repo)

    assert (found.state, found.records, found.read, found.unread) == ("none", (), 0, 1)
    assert "not UTF-8" in adrs.payload(found)["note"]


def test_a_repo_that_cannot_be_read_is_reported_not_raised(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)

    found = _find(repo, "0" * 40)

    assert found.state == "unreadable"
    assert found.error
    assert adrs.payload(found)["error"] == found.error
