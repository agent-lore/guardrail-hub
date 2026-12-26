"""Shared fixtures: tiny real git repos with synthetic kit artifacts.

Every data-layer and web test runs against repos built here — never against the
user's real checkouts.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest

from guardrail_hub.kit import kit_root, load_manifest
from guardrail_hub.models import RepoEntry

_METRICS_TEMPLATE: dict[str, Any] = {
    "schema": 1,
    "graph": {
        "components": {
            "Core": {"fan_in": 1, "fan_out": 1, "instability": 0.5},
            "Web": {"fan_in": 0, "fan_out": 2, "instability": 1.0},
        },
        "component_cycles": [],
        "cross_component_edges": 5,
        "cross_component_module_edges": 5,
        "module_cycle_count": 0,
        "module_cycles": [],
        "tier_skipping": [],
        "tier_skipping_edges": 0,
        "longest_component_chain": 2,
    },
    "size": {
        "components": {
            "Core": {"modules": 2, "lines": 300, "sloc": 200},
            "Web": {"modules": 1, "lines": 150, "sloc": 100},
        },
        "total_sloc": 300,
        "total_lines": 450,
        "total_modules": 3,
        "max_module_lines": 200,
        "max_module": "core.py",
        "modules_over_800": [],
    },
    "complexity": {
        "components": {
            "Core": {"max_complexity": 6, "functions_over_10": 0},
            "Web": {"max_complexity": 3, "functions_over_10": 0},
        },
        "total_functions": 20,
        "functions_over_10": 0,
        "max": 6,
        "median": 2,
        "p90": 5,
        "function_lengths": {
            "max": 40,
            "max_function": "fixture.core.load",
            "median": 8,
            "over_75": 0,
            "p90": 20,
        },
        "top_functions": [],
    },
    "modules": {
        "fixture.core": {"functions": 12, "lines": 300, "max_complexity": 6, "sloc": 200},
        "fixture.web": {"functions": 8, "lines": 150, "max_complexity": 3, "sloc": 100},
    },
    "domain": {"models": 4, "associations": 2, "models_without_docstrings": 0},
    "seams": {
        "cross_module_private_refs": 2,
        "cross_module_private_detail": ["fixture.web -> fixture.core._load (x2)"],
        "tests_private_imports": 1,
        "tests_private_detail": ["tests/test_core.py -> fixture.core._load"],
    },
    "tests": {"src_lines": 300, "test_lines": 300, "ratio": 1.0},
}

_ARCHITECTURE_TOML = """
[project]
root_package = "fixture"
src_layout = "src"

[components]
Core = ["fixture.core"]
Web = ["fixture.web"]

[tiers]
Entrypoints = ["Web"]
Core = ["Core"]

[budgets]
cross_component_module_edges = 5
component_cycles = 0
module_cycles = 0
"""


def _run(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


def make_metrics(**overrides: Any) -> dict[str, Any]:
    """Deep-copy the template metrics with top-level section overrides."""
    metrics = json.loads(json.dumps(_METRICS_TEMPLATE))
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(metrics.get(key), dict):
            metrics[key].update(value)
        else:
            metrics[key] = value
    return metrics


def commit_snapshot(
    repo: Path, metrics: dict[str, Any] | str, message: str = "update", subdir: str = ""
) -> str:
    """Write metrics.json (dict, or a raw string for malformed cases) and commit."""
    generated = (repo / subdir if subdir else repo) / "docs" / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    content = metrics if isinstance(metrics, str) else json.dumps(metrics, indent=2)
    (generated / "metrics.json").write_text(content, encoding="utf-8")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", message, "--no-verify")
    return _run(repo, "rev-parse", "--short", "HEAD").strip()


def make_repo(root: Path, snapshots: list[dict[str, Any] | str] | None = None) -> Path:
    """A real git repo with architecture.toml and a committed snapshot sequence."""
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "test@example.com")
    _run(repo, "config", "user.name", "Test")
    docs = repo / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "architecture.toml").write_text(_ARCHITECTURE_TOML, encoding="utf-8")
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    for i, snapshot in enumerate(snapshots if snapshots is not None else [make_metrics()]):
        commit_snapshot(repo, snapshot, message=f"snapshot {i}")
    return repo


def apply_core_kit(repo: Path, *, layering_at_alt: bool = False) -> None:
    """Copy the canonical core kit files into a fixture repo verbatim."""
    for kit_file in load_manifest():
        if kit_file.role.startswith("adapter-"):
            continue
        dest_rel = kit_file.path
        if layering_at_alt and kit_file.alt_paths and "layering" in kit_file.path:
            dest_rel = kit_file.alt_paths[0]
        dest = repo / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kit_root() / kit_file.path, dest)
    (repo / "tests" / "guardrail" / "KIT_VERSION").write_text("1.0.0\n", encoding="utf-8")


def make_monorepo(
    root: Path, subdir: str = "server", snapshots: list[dict[str, Any] | str] | None = None
) -> Path:
    """A git repo whose kit instance lives under a subdirectory (monorepo shape)."""
    repo = root / "mono"
    repo.mkdir(parents=True, exist_ok=True)
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "test@example.com")
    _run(repo, "config", "user.name", "Test")
    docs = repo / subdir / "docs"
    docs.mkdir(parents=True)
    (docs / "architecture.toml").write_text(_ARCHITECTURE_TOML, encoding="utf-8")
    (repo / "README.md").write_text("monorepo fixture\n", encoding="utf-8")
    for i, snapshot in enumerate(snapshots if snapshots is not None else [make_metrics()]):
        commit_snapshot(repo, snapshot, message=f"snapshot {i}", subdir=subdir)
    return repo


def commit_files(repo: Path, files: dict[str, str], message: str = "change") -> str:
    """Write repo-relative files and commit them together (for co-change fixtures)."""
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", message, "--no-verify")
    return _run(repo, "rev-parse", "--short", "HEAD").strip()


def add_origin(repo: Path, url: Path | str) -> None:
    """Point a fixture repo's ``origin`` at a local path (or any URL)."""
    _run(repo, "remote", "add", "origin", str(url))


def clone_of(origin: Path, dest: Path) -> Path:
    """A real ``git clone`` of a fixture repo — the 'working copy' in checkout tests."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--quiet", str(origin), str(dest)],
        capture_output=True,
        text=True,
        check=True,
    )
    _run(dest, "config", "user.email", "test@example.com")
    _run(dest, "config", "user.name", "Test")
    return dest


@pytest.fixture(autouse=True, scope="session")
def _no_repo_above_the_fixtures(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """A fixture directory that is not a repo is not one for git either: git
    stops looking at the temporary directory, wherever that is (``--basetemp``
    can put it inside this checkout)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path_factory.getbasetemp()))
        yield


@pytest.fixture
def fixture_repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path)


@pytest.fixture
def fixture_entry(fixture_repo: Path) -> RepoEntry:
    return RepoEntry(name="fixture", path=fixture_repo, family="test")


def git(repo: Path, *args: str) -> str:
    """Test helper: run git in a fixture repo."""
    return _run(repo, *args)


# ── a project the real analyzer can measure ─────────────────────────────

_MINI_ARCHITECTURE = """\
[project]
root_package = "mini"
src_layout = "src"

[components]
Core = ["mini.core"]
Api = ["mini.api", "mini"]
{extra_components}
[tiers]
Entrypoints = ["Api"]
Core = [{core_tier}]

[budgets]
component_cycles = 0

[domain]
include_modules = []
exclude_modules = []
"""

_MINI_SOURCES = {
    "src/mini/__init__.py": "",
    "src/mini/core.py": "def double(x: int) -> int:\n    return 2 * x\n",
    "src/mini/api.py": (
        "from mini.core import double\n\n\ndef handle(x: int) -> int:\n    return double(x)\n"
    ),
    "tests/test_core.py": "def test_nothing() -> None:\n    assert True\n",
}


def mini_architecture(with_store: bool = False) -> str:
    """architecture.toml for the mini project (optionally with its Store component)."""
    return _MINI_ARCHITECTURE.format(
        extra_components='Store = ["mini.store"]\n' if with_store else "",
        core_tier='"Core", "Store"' if with_store else '"Core"',
    )


# A policy decision and a recorded outcome: things an architecture.toml says
# about the commit that holds it, not about the code it is laid over.
MINI_POLICY = """
[review]
enforce_new_edges = true

[[quality.outcomes]]
intervention = "split the api"
measure = "review time"
baseline = "2026-01"
followup = "2026-02"
reference = "docs/outcomes.md"
before = 4
after = 2
"""


def make_measurable_repo(root: Path, subdir: str = "") -> tuple[Path, list[str]]:
    """A git repo holding a tiny real Python project, in three mainline commits.

    Returns ``(repo, [pre_kit, adopted, grown])`` full shas: the first commit
    has no architecture.toml (it predates the kit); the second adopts it; the
    third adds a ``Store`` component and the dependency ``Api -> Store``.
    """
    repo = root / "measurable"
    repo.mkdir(parents=True, exist_ok=True)
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "test@example.com")
    _run(repo, "config", "user.name", "Test")
    prefix = f"{subdir}/" if subdir else ""

    def commit(files: dict[str, str], message: str) -> str:
        commit_files(repo, {prefix + rel: text for rel, text in files.items()}, message)
        return _run(repo, "rev-parse", "HEAD").strip()

    pre_kit = commit(_MINI_SOURCES, "source only")
    adopted = commit({"docs/architecture.toml": mini_architecture()}, "adopt the kit")
    grown = commit(
        {
            "docs/architecture.toml": mini_architecture(with_store=True),
            "src/mini/store.py": "ROWS: list[int] = []\n",
            "src/mini/api.py": (
                "from mini.core import double\nfrom mini.store import ROWS\n\n\n"
                "def handle(x: int) -> int:\n    ROWS.append(x)\n    return double(x)\n"
            ),
        },
        "add a store",
    )
    return repo, [pre_kit, adopted, grown]


def away_during_one_call(
    monkeypatch: pytest.MonkeyPatch, owner: object, name: str, checkout: Path
) -> None:
    """The next call of ``owner.name`` finds ``checkout`` gone. It is back,
    unchanged, as soon as that call ends, and later calls are the real ones."""
    real = getattr(owner, name)

    def away(*args: object, **more: object) -> object:
        monkeypatch.setattr(owner, name, real)
        hidden = checkout.with_name(checkout.name + ".away")
        checkout.rename(hidden)
        try:
            return real(*args, **more)
        finally:
            hidden.rename(checkout)

    monkeypatch.setattr(owner, name, away)


def git_killed_on(monkeypatch: pytest.MonkeyPatch, bin_dir: Path, argument: str) -> None:
    """Put a git first on PATH that is killed whenever it is given ``argument``
    (as the kernel kills one for memory) and is the real git for anything else."""
    real = shutil.which("git")
    bin_dir.mkdir()
    fake = bin_dir / "git"
    assert real is not None
    script = f'#!/bin/sh\ncase " $* " in *" {argument} "*) kill -9 $$ ;; esac\n'
    script += f'exec {shlex.quote(real)} "$@"\n'
    fake.write_text(script, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)


# ── A Lithos MCP endpoint stand-in ─────────────────────────────────────

_STUB_DEFAULTS: dict[str, dict[str, Any]] = {
    "lithos_agent_register": {"success": True, "created": True},
    "lithos_task_create": {"task_id": "stub-task-1", "title": "stubbed"},
    "lithos_task_list": {"tasks": []},
}


@dataclass
class LithosStub:
    """Just enough of Lithos's streamable-HTTP MCP endpoint for the real MCP
    SDK client, over an in-memory transport: each tool answers from a queue
    of envelopes (else a success) and every call is recorded. Never a live Lithos.
    """

    answers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def http_client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))

    def tools(self) -> list[str]:
        return [name for name, _ in self.calls]

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST":
            return httpx2.Response(405 if request.method == "GET" else 200)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx2.Response(202)  # a notification
        result = self._result(message.get("method", ""), message.get("params") or {})
        body = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return httpx2.Response(200, json=body, headers={"mcp-session-id": "stub-session"})

    def _result(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": params.get("protocolVersion"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "lithos-stub", "version": "0"},
            }
        if method == "tools/list":
            schema = {"type": "object"}
            return {"tools": [{"name": n, "inputSchema": schema} for n in _STUB_DEFAULTS]}
        name, arguments = params["name"], params.get("arguments") or {}
        self.calls.append((name, arguments))
        queued = self.answers.get(name) or []
        payload = queued.pop(0) if queued else _STUB_DEFAULTS[name]
        content = [{"type": "text", "text": json.dumps(payload)}]
        return {"content": content, "structuredContent": payload, "isError": False}
