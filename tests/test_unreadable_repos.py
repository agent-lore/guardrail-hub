"""Rule 4, for every page at once: a checkout the hub cannot read is that
repo's badge. It is never a 500, it never hides the repos beside it, and it is
never shown as a repo with nothing to report."""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.conftest import commit_files, make_metrics, make_monorepo, make_repo

from guardrail_hub.config import HubConfig, MeasureConfig, ServerConfig
from guardrail_hub.kit import kit_root
from guardrail_hub.models import RepoEntry
from guardrail_hub.web import create_app

# What stands in for each parameter of a route, in its path or its query. A
# route with a required parameter not named here fails the test, so a new one
# has to say what it reads.
_PARAMETERS = {
    "doc_path": "index.md",
    "file_path": "README.md",
    "revision": "HEAD",
    "metric": "module_lines",
    "target": "pkg.core",
}
# Routes that answer 404 for the healthy repo too: this fixture has no Lithos
# to file a task in. Every other route must answer 200 there, which is what
# says the matrix asked each route a question it can answer.
_NOT_IN_THIS_FIXTURE = {"/attention/task"}


def _missing(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return root / "nope"


def _a_file(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = root / "a-file"
    path.write_text("a file where the checkout was", encoding="utf-8")
    return path


def _not_a_repo(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = root / "plain"
    (path / "docs").mkdir(parents=True)
    return path


def _a_name_the_filesystem_refuses(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return root / (
        "x" * 300
    )  # looking at it is an error, as under a parent that may not be entered


def _no_entry(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = make_repo(root / "locked", snapshots=[make_metrics()])
    path.chmod(0)
    return path


def _a_locked_subdir(root: Path, monkeypatch: pytest.MonkeyPatch) -> RepoEntry:
    """One kit instance of a monorepo, whose directory may not be entered: git
    answers for the checkout, and nothing under the instance can be read."""
    path = make_monorepo(root / "locked-instance")
    (path / "server").chmod(0)
    return RepoEntry(name="broken", path=path, family="test", subdir="server")


def _git_cannot_answer(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A healthy checkout in which every git is killed before it says anything."""
    path = make_repo(root / "killed", snapshots=[make_metrics()])
    real = shutil.which("git")
    assert real is not None
    fake = root / "bin" / "git"
    fake.parent.mkdir()
    script = f'#!/bin/sh\ncase "$PWD/" in {shlex.quote(str(path))}/*) kill -9 $$ ;; esac\n'
    script += f'exec {shlex.quote(real)} "$@"\n'
    fake.write_text(script, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent), prepend=os.pathsep)
    return path


_NOT_AS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root may enter any directory")

_BROKEN = [
    _missing,
    _a_file,
    _not_a_repo,
    _a_name_the_filesystem_refuses,
    pytest.param(_no_entry, marks=_NOT_AS_ROOT),
    pytest.param(_a_locked_subdir, marks=_NOT_AS_ROOT),
    _git_cannot_answer,
]


@pytest.fixture(params=_BROKEN, ids=lambda broken: getattr(broken, "__name__", "").strip("_"))
def fleet(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """A healthy repo registered beside one the hub cannot read."""
    healthy = make_repo(tmp_path / "healthy", snapshots=[make_metrics()])
    commit_files(healthy, {"docs/generated/index.md": "# Index\n"}, "a generated page")
    made = request.param(tmp_path, monkeypatch)
    broken = made if isinstance(made, RepoEntry) else RepoEntry("broken", made, family="test")
    config = HubConfig(
        repos=(RepoEntry(name="healthy", path=healthy, family="test"), broken),
        server=ServerConfig(),
    )
    try:
        yield TestClient(create_app(config), raise_server_exceptions=False)
    finally:
        with contextlib.suppress(OSError):
            broken.root.chmod(0o755)  # so the temporary directory can be removed


def _pages(client: TestClient, repo: str) -> dict[str, str]:
    """Every GET route the app registers, asked about ``repo``: route -> URL."""
    app = cast(FastAPI, client.app)
    values = {"name": repo, "repo": repo, **_PARAMETERS}
    pages = {}
    for route, methods in app.openapi()["paths"].items():
        if "get" not in methods:
            continue
        asked = methods["get"].get("parameters", [])
        query = {
            p["name"]: values[p["name"]]
            for p in asked
            if p["in"] == "query" and (p.get("required") or p["name"] in values)
        }
        pages[route] = str(httpx2.URL(route.format(**values), params=query))
    return pages


def test_the_matrix_asks_every_route_a_question_it_can_answer(fleet: TestClient) -> None:
    answers = {route: fleet.get(url).status_code for route, url in _pages(fleet, "healthy").items()}

    assert {route for route, status in answers.items() if status != 200} == _NOT_IN_THIS_FIXTURE
    assert all(answers[route] == 404 for route in _NOT_IN_THIS_FIXTURE)


def test_no_page_fails_for_a_repo_that_cannot_be_read(fleet: TestClient) -> None:
    answers = {route: fleet.get(url).status_code for route, url in _pages(fleet, "broken").items()}

    assert not {route: status for route, status in answers.items() if status >= 500}
    # Its own page is one of them, and it renders: that is where its badge is.
    assert answers["/repos/{name}"] == 200


def test_the_repos_beside_it_are_still_shown(fleet: TestClient) -> None:
    for page in ("/", "/health", "/drift", "/compare"):
        response = fleet.get(page)
        assert response.status_code == 200, page
        assert "healthy" in response.text, page
    assert not fleet.get("/health").json()["repos"]["healthy"]["error"]


def test_a_repo_that_cannot_be_read_is_not_shown_as_one_with_nothing_to_report(
    fleet: TestClient, request: pytest.FixtureRequest
) -> None:
    overview = fleet.get("/").text
    assert "broken" in overview
    assert "on </span>" not in overview  # no branch was read, so none is named
    assert fleet.get("/health").json()["repos"]["broken"]["error"]
    # No ledger was read, and no kit was compared: neither page may say "none".
    # (A ledger is git's history, so git reads it for an instance whose
    # directory is locked: that one is read, and says what it found.)
    if request.node.callspec.params["fleet"] is not _a_locked_subdir:
        ledger = fleet.get("/ledger").text
        assert '<a href="/repos/broken">broken</a>' in ledger
        assert "in the repos that were read" in ledger
    drift = fleet.get("/drift").text
    panel = drift[drift.index("<h2>broken") :]
    assert "clean" not in panel and "match the canon" not in panel


# ── One path inside a checkout that is otherwise fine ──────────────────

GUARDRAIL = "tests/guardrail"
KIT = ("_index.py", "AGENTS.md")


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        yield
    finally:
        path.chmod(mode)


@contextlib.contextmanager
def _not_text(path: Path) -> Iterator[None]:
    """The file holds bytes that are no encoding of anything the hub reads."""
    kept = path.read_bytes()
    path.write_bytes(b"\xff\xfe [[ not text \x00")
    try:
        yield
    finally:
        path.write_bytes(kept)


@contextlib.contextmanager
def _away(path: Path) -> Iterator[None]:
    hidden = path.with_name(path.name + ".away")
    path.rename(hidden)
    try:
        yield
    finally:
        hidden.rename(path)


@contextlib.contextmanager
def _a_link_to_itself(path: Path) -> Iterator[None]:
    with _away(path):
        path.symlink_to(path)
        try:
            yield
        finally:
            path.unlink()


def _paths(repo: Path) -> list[Path]:
    """Every directory and file of a checkout, deepest first, with ``.git``
    as one path: what is under it is git's, and git answers for it."""
    inside = [p for p in repo.rglob("*") if ".git" not in p.relative_to(repo).parts]
    return [*sorted(inside, reverse=True), repo / ".git"]


@pytest.mark.parametrize(
    "damaged",
    [pytest.param(_locked, marks=_NOT_AS_ROOT), _not_text, _away, _a_link_to_itself],
    ids=lambda d: d.__name__,
)
def test_no_page_fails_whatever_one_path_of_a_checkout_has_become(
    tmp_path: Path, damaged: Callable[[Path], contextlib.AbstractContextManager[None]]
) -> None:
    """Each path of a checkout in turn cannot be read, is not text, is gone,
    or is a link to itself, beside a healthy repo. No page fails, the healthy repo is still
    shown, and the checkout reads as it did once the path is back."""
    healthy = make_repo(tmp_path / "healthy", snapshots=[make_metrics()])
    repo = make_repo(tmp_path / "damaged", snapshots=[make_metrics()])
    # One kit file and the version marker stand for the kit: every kit file
    # is read by the same code, and comparing them all is most of a minute.
    kit = {name: (kit_root() / GUARDRAIL / name).read_text(encoding="utf-8") for name in KIT}
    files = {f"{GUARDRAIL}/{name}": text for name, text in kit.items()}
    files |= {f"{GUARDRAIL}/KIT_VERSION": "1.0.0\n", "docs/generated/index.md": "# Index\n"}
    commit_files(repo, files, "some of a kit and a generated page")
    config = HubConfig(
        repos=(
            RepoEntry(name="healthy", path=healthy, family="test"),
            RepoEntry(name="damaged", path=repo, family="test"),
        ),
        server=ServerConfig(),
        # The hub measures: a commit it has no measurement of yet is looked
        # for on disk in one more place.
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    whole = TestClient(create_app(config)).get("/health").json()["repos"]["damaged"]
    failed, hidden, stuck = {}, [], []

    for path in _paths(repo):
        if damaged is _not_text and path.is_dir():
            continue
        where = str(path.relative_to(repo))
        client = TestClient(create_app(config), raise_server_exceptions=False)
        with damaged(path):
            for route, url in _pages(client, "damaged").items():
                if (status := client.get(url).status_code) >= 500:
                    failed[where, route] = status
            if "healthy" not in client.get("/").text:
                hidden.append(where)
        if client.get("/health").json()["repos"]["damaged"] != whole:
            stuck.append(where)

    assert not failed
    assert not hidden
    assert not stuck
