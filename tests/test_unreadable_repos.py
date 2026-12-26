"""Rule 4, for every page at once: a checkout the hub cannot read is that
repo's badge. It is never a 500, it never hides the repos beside it, and it is
never shown as a repo with nothing to report."""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.conftest import commit_files, make_metrics, make_repo

from guardrail_hub.config import HubConfig, ServerConfig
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


_BROKEN = [
    _missing,
    _a_file,
    _not_a_repo,
    _a_name_the_filesystem_refuses,
    pytest.param(
        _no_entry,
        marks=pytest.mark.skipif(os.geteuid() == 0, reason="root may enter any directory"),
    ),
    _git_cannot_answer,
]


@pytest.fixture(params=_BROKEN, ids=lambda broken: getattr(broken, "__name__", "").strip("_"))
def fleet(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """A healthy repo registered beside one the hub cannot read."""
    healthy = make_repo(tmp_path / "healthy", snapshots=[make_metrics()])
    commit_files(healthy, {"docs/generated/index.md": "# Index\n"}, "a generated page")
    broken = request.param(tmp_path, monkeypatch)
    config = HubConfig(
        repos=(
            RepoEntry(name="healthy", path=healthy, family="test"),
            RepoEntry(name="broken", path=broken, family="test"),
        ),
        server=ServerConfig(),
    )
    try:
        yield TestClient(create_app(config), raise_server_exceptions=False)
    finally:
        with contextlib.suppress(OSError):
            broken.chmod(0o755)  # so the temporary directory can be removed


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
    fleet: TestClient,
) -> None:
    overview = fleet.get("/").text
    assert "broken" in overview
    assert "on </span>" not in overview  # no branch was read, so none is named
    assert fleet.get("/health").json()["repos"]["broken"]["error"]
    # No ledger was read, and no kit was compared: neither page may say "none".
    ledger = fleet.get("/ledger").text
    assert '<a href="/repos/broken">broken</a>' in ledger
    assert "in the repos that were read" in ledger
    drift = fleet.get("/drift").text
    panel = drift[drift.index("<h2>broken") :]
    assert "clean" not in panel and "match the canon" not in panel
