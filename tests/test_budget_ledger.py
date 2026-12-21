"""Unit tests for the budget-change ledger miner."""

from __future__ import annotations

from pathlib import Path

from tests.conftest import git, make_metrics, make_monorepo, make_repo

from guardrail_hub import gitio
from guardrail_hub.budget_ledger import mine_ledger, raise_counts
from guardrail_hub.models import RepoEntry


def _commit_budgets(repo: Path, budgets: str, subdir: str = "", message: str = "budgets") -> None:
    docs = (repo / subdir if subdir else repo) / "docs"
    (docs / "architecture.toml").write_text(
        f'[project]\nroot_package = "fixture"\n\n[budgets]\n{budgets}\n', encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, "--no-verify")


def test_ledger_records_raises_lowers_adds_and_removals(tmp_path: Path) -> None:
    # The ledger reads what a repo declared at the time: keys the kit has since
    # removed (cross_component_edges, max_module_lines) still have a history.
    repo = make_repo(tmp_path)  # baseline architecture.toml from the fixture
    _commit_budgets(repo, "cross_component_edges = 7\nmodule_cycles = 0")
    _commit_budgets(repo, "cross_component_edges = 9\nmodule_cycles = 0")  # raise
    _commit_budgets(repo, "cross_component_edges = 8\nmax_module_lines = 800")  # lower/add/remove
    entry = RepoEntry(name="fixture", path=repo)

    events = mine_ledger(entry, "main")

    described = [(e.key, e.old, e.new, e.kind) for e in events]
    assert ("cross_component_edges", 7, 9, "raise") in described
    assert ("cross_component_edges", 9, 8, "lower") in described
    assert ("max_module_lines", None, 800, "added") in described
    assert ("module_cycles", 0, None, "removed") in described


def test_first_snapshot_is_baseline_not_events(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)  # fixture toml already declares budgets

    events = mine_ledger(RepoEntry(name="fixture", path=repo), "main")

    assert events == ()  # adopting the kit is not a budget "event"


def test_malformed_snapshot_is_skipped(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    _commit_budgets(repo, "cross_component_module_edges = 7")
    (repo / "docs" / "architecture.toml").write_text("not [ valid toml", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "broken", "--no-verify")
    _commit_budgets(repo, "cross_component_module_edges = 9")

    events = mine_ledger(RepoEntry(name="fixture", path=repo), "main")

    # baseline(5)->7 then 7->9; the malformed middle commit is skipped, not a break
    changes = [(e.old, e.new) for e in events if e.key == "cross_component_module_edges"]
    assert changes == [(5, 7), (7, 9)]


def test_subdir_entry_mines_under_subdir(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path, subdir="server", snapshots=[make_metrics()])
    _commit_budgets(repo, "cross_component_edges = 5", subdir="server")
    _commit_budgets(repo, "cross_component_edges = 6", subdir="server")
    entry = RepoEntry(name="mono-server", path=repo, subdir="server")

    events = mine_ledger(entry, "main")

    assert [(e.key, e.kind) for e in events][-1] == ("cross_component_edges", "raise")


def test_raise_counts_only_counts_raises() -> None:
    import datetime

    from guardrail_hub.models import BudgetEvent

    day = datetime.date(2026, 7, 11)
    events = (
        BudgetEvent(key="edges", old=5, new=7, sha="a", date=day),
        BudgetEvent(key="edges", old=7, new=9, sha="b", date=day),
        BudgetEvent(key="edges", old=9, new=8, sha="c", date=day),  # lower
        BudgetEvent(key="cycles", old=None, new=0, sha="d", date=day),  # added
    )

    assert raise_counts(events) == {"edges": 2}


def _commit_exception(repo: Path, name: str, body: str | None, message: str = "exception") -> None:
    folder = repo / "docs" / "architecture-exceptions"
    folder.mkdir(parents=True, exist_ok=True)
    if body is None:
        (folder / name).unlink()
    else:
        (folder / name).write_text(body, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, "--no-verify")


def _length_exception(limit: int) -> str:
    return (
        'metric = "function_length"\ntarget = "pkg.cli.build_parser"\n'
        + f'limit = {limit}\nreason = "flat declarations"\nreview = "PR #1"\n'
    )


def test_exception_files_are_ledger_events_beside_budgets(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    _commit_exception(repo, "parser-length.toml", _length_exception(360))  # added
    _commit_exception(repo, "parser-length.toml", _length_exception(420))  # raise
    _commit_exception(
        repo,
        "web-store.toml",
        'metric = "component_edge"\ntarget = "Web -> Store"\nreason = "r"\nreview = "PR #2"\n',
    )  # a dependency exception has no limit
    _commit_exception(repo, "parser-length.toml", None)  # retired
    entry = RepoEntry(name="fixture", path=repo)

    events = mine_ledger(entry, "main")

    described = [(e.source, e.key, e.old, e.new, e.kind) for e in events]
    assert described == [
        ("exception", "function_length: pkg.cli.build_parser", None, 360, "added"),
        ("exception", "function_length: pkg.cli.build_parser", 360, 420, "raise"),
        ("exception", "component_edge: Web -> Store", None, None, "added"),
        ("exception", "function_length: pkg.cli.build_parser", 420, None, "removed"),
    ]
    assert raise_counts(events) == {"function_length: pkg.cli.build_parser": 1}


def test_exception_present_at_adoption_is_baseline_and_bad_files_are_skipped(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    _commit_exception(repo, "broken.toml", "not [ valid toml")
    _commit_exception(repo, "notes.md", "not an exception")

    assert mine_ledger(RepoEntry(name="fixture", path=repo), "main") == ()


def test_inline_exceptions_count_too(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    _commit_budgets(
        repo,
        "cross_component_edges = 5\n\n[[exceptions]]\n" + _length_exception(300),
    )

    events = mine_ledger(RepoEntry(name="fixture", path=repo), "main")

    assert ("exception", "added", 300) in [(e.source, e.kind, e.new) for e in events]


def test_subdir_entry_reads_its_own_exceptions_dir(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path, subdir="server", snapshots=[make_metrics()])
    _commit_budgets(repo, "cross_component_edges = 5", subdir="server")
    folder = repo / "server" / "docs" / "architecture-exceptions"
    folder.mkdir(parents=True)
    (folder / "parser.toml").write_text(_length_exception(360), encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "exception", "--no-verify")
    entry = RepoEntry(name="mono-server", path=repo, subdir="server")

    events = mine_ledger(entry, "main")

    assert [(e.source, e.kind) for e in events][-1] == ("exception", "added")


def _commit_raw(repo: Path, rel: str, raw: bytes | None, message: str = "edit") -> None:
    target = repo / rel
    if raw is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, "--no-verify")


EXC = "docs/architecture-exceptions/parser-length.toml"


def _kinds(repo: Path) -> list[tuple[str, int | None, int | None, str]]:
    events = mine_ledger(RepoEntry(name="fixture", path=repo), "main")
    return [(e.key, e.old, e.new, e.kind) for e in events if e.source == "exception"]


def test_unreadable_file_between_two_limits_is_one_raise_not_remove_and_add(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    _commit_raw(repo, EXC, _length_exception(100).encode())
    _commit_raw(repo, EXC, b"not [ valid toml")
    _commit_raw(repo, EXC, _length_exception(110).encode())

    key = "function_length: pkg.cli.build_parser"
    assert _kinds(repo) == [(key, None, 100, "added"), (key, 100, 110, "raise")]


def test_undecodable_history_never_breaks_the_scan(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    _commit_raw(repo, EXC, _length_exception(100).encode())
    cp1252 = _length_exception(100).replace("flat declarations", "café").encode("cp1252")
    _commit_raw(repo, EXC, cp1252)  # not UTF-8: a gap, its last state carries over
    _commit_raw(repo, "docs/architecture.toml", b'[budgets]\nnote = "caf\xe9"\n')  # skipped
    _commit_raw(repo, EXC, _length_exception(100).encode())

    assert _kinds(repo) == [("function_length: pkg.cli.build_parser", None, 100, "added")]


def test_only_direct_children_count_like_the_kit_reads_them(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    _commit_raw(repo, "docs/architecture-exceptions/café.toml", _length_exception(100).encode())
    (repo / "docs/architecture-exceptions/archive").mkdir()
    git(
        repo,
        "mv",
        "docs/architecture-exceptions/café.toml",
        "docs/architecture-exceptions/archive/",
    )
    git(repo, "commit", "-q", "-m", "archive it", "--no-verify")

    key = "function_length: pkg.cli.build_parser"
    assert _kinds(repo) == [(key, None, 100, "added"), (key, 100, None, "removed")]


def test_each_blob_is_parsed_once_per_scan(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path)
    for n in range(5):
        _commit_raw(
            repo,
            f"docs/architecture-exceptions/f{n}.toml",
            _length_exception(100 + n).replace("build_parser", f"f{n}").encode(),
        )
    reads: list[str] = []
    real = gitio.blob_bytes
    monkeypatch.setattr(gitio, "blob_bytes", lambda path, oid: reads.append(oid) or real(path, oid))

    assert len(_kinds(repo)) == 5
    assert len(reads) == len(set(reads)) == 6  # five exception files and one architecture.toml
