"""Architecture decision records that name a file: what counts as naming it,
what is quoted, and that they are read from the commit and never trusted."""

from __future__ import annotations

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


def test_a_file_name_two_modules_share_names_neither() -> None:
    text = "# Settings\n\n`config.py` reads the environment; `CliConfig` wraps it\n"

    cli = _record(text, "shop.cli.config")

    assert cli is not None
    assert dict(cli.matched) == {"class": 1}  # the class is its own, the file name is not
    assert _record(text, "shop.web.config") is None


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


# ── Which records are listed ───────────────────────────────────────────


def test_a_record_whose_title_names_the_module_comes_first() -> None:
    texts = {
        "docs/adr/0001-paths.md": "# Layout\n\n`lcma/edge_store.py` and `EdgeStore`\n",
        "docs/adr/0002-edges.md": "# EdgeStore hides the database\n\nIt does.\n",
        "docs/adr/0003-other.md": "# Billing\n\nNothing about edges.\n",
    }

    found = adrs.select(texts, _terms())

    assert found.state == "found"
    assert [r.path for r in found.records] == ["docs/adr/0002-edges.md", "docs/adr/0001-paths.md"]
    assert (found.read, found.more) == (3, 0)


def test_more_records_than_are_listed_are_counted() -> None:
    texts = {
        f"docs/adr/{n:04}-edges.md": "# Edges\n\n`EdgeStore`\n"
        for n in range(adrs.RECORDS_SHOWN + 2)
    }

    found = adrs.select(texts, _terms())

    assert len(found.records) == adrs.RECORDS_SHOWN
    assert found.more == 2


def test_no_records_at_all_is_not_the_same_as_none_naming_the_file() -> None:
    kept = adrs.select({"docs/adr/0001-billing.md": "# Billing\n"}, _terms())

    assert adrs.select({}, _terms()).state == "absent"
    assert (kept.state, kept.read) == ("none", 1)
    assert "keeps no decision records" in adrs.payload(adrs.select({}, _terms()))["note"]
    assert "none names this file" in adrs.payload(kept)["note"]


def test_the_answer_carries_the_records_as_data() -> None:
    texts = {"docs/adr/0001-edges.md": "---\nstatus: accepted\n---\n# Edges\n\n`EdgeStore`\n"}

    answer = adrs.payload(adrs.select(texts, _terms()))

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


def test_a_record_naming_a_module_is_listed_for_its_file_and_not_for_another(
    tmp_path: Path,
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {RECORD: ABOUT_CORE}, "record a decision")
    entry = _entry(repo)
    store = RepoStore(HubConfig(repos=(entry,), server=ServerConfig()))

    core = store.decision_records(entry, _head(repo), MINI, "mini.core", [CORE])
    api = store.decision_records(entry, _head(repo), MINI, "mini.api", [API])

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

    found = adrs.mentioning(_entry(repo), _head(repo), MINI, "mini.core", [CORE])

    assert found.state == "absent"


def test_records_are_read_at_the_commit_not_from_the_working_tree(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    before = _head(repo)
    commit_files(repo, {RECORD: ABOUT_CORE}, "record a decision")
    after = _head(repo)
    (repo / "docs" / "adr" / "0002-uncommitted.md").write_text("# Draft\n\n`mini.core`\n")
    (repo / RECORD).unlink()

    then = adrs.mentioning(_entry(repo), before, MINI, "mini.core", [CORE])
    now = adrs.mentioning(_entry(repo), after, MINI, "mini.core", [CORE])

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

    found = adrs.mentioning(_entry(repo), _head(repo), MINI, "mini.core", [CORE])

    assert (found.state, found.read) == ("none", 1)


def test_a_monorepo_instance_reads_its_own_records(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    files = {
        "server/" + RECORD: ABOUT_CORE,
        "docs/adr/0001-root.md": "# The other project\n\n`mini.core`\n",
    }
    commit_files(repo, files, "records in two projects")

    found = adrs.mentioning(_entry(repo, "server"), _head(repo), MINI, "mini.core", [CORE])

    assert [r.path for r in found.records] == [RECORD]  # as get_source takes it
    assert found.read == 1


def test_an_oversized_record_is_left_unread_and_said_so(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    huge = "# Huge\n\n`mini.core`\n" + "x" * adrs.MAX_BYTES
    commit_files(repo, {RECORD: ABOUT_CORE, "docs/adr/0002-huge.md": huge}, "two records")

    found = adrs.mentioning(_entry(repo), _head(repo), MINI, "mini.core", [CORE])

    assert [r.path for r in found.records] == [RECORD]
    assert (found.read, found.unread) == (1, 1)
    assert "1 left unread" in adrs.payload(found)["note"]


def test_only_the_newest_records_of_a_very_long_list_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adrs, "RECORDS_READ", 2)
    repo, _ = make_measurable_repo(tmp_path)
    files = {f"docs/adr/000{n}-core.md": f"# Record {n}\n\n`mini.core`\n" for n in (1, 2, 3)}
    commit_files(repo, files, "three records")

    found = adrs.mentioning(_entry(repo), _head(repo), MINI, "mini.core", [CORE])

    assert [r.title for r in found.records] == ["Record 2", "Record 3"]
    assert (found.read, found.unread) == (2, 1)


def test_a_record_that_is_not_text_is_read_without_failing(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    path = repo / "docs" / "adr" / "0001-binary.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"# Bin\xff\xfe\n\n`mini.core` \x00 here\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a record that is not utf-8", "--no-verify")

    found = adrs.mentioning(_entry(repo), _head(repo), MINI, "mini.core", [CORE])

    (record,) = found.records
    assert record.mentions[0].text == "`mini.core` here"


def test_a_repo_that_cannot_be_read_is_reported_not_raised(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)

    found = adrs.mentioning(_entry(repo), "0" * 40, MINI, "mini.core", [CORE])

    assert found.state == "unreadable"
    assert found.error
    assert adrs.payload(found)["error"] == found.error
