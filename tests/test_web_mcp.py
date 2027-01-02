"""The MCP endpoint, over a hub-measured fixture repo.

The tools are called directly, and through ``/mcp`` as an MCP client would.
Lithos is always a fake here: no test talks to a real Lithos.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from tests.conftest import (
    LithosStub,
    commit_files,
    git,
    make_measurable_repo,
    mini_architecture,
)

from guardrail_hub import mcp_answers, measure, triage
from guardrail_hub.config import HubConfig, LithosConfig, MeasureConfig, ServerConfig
from guardrail_hub.errors import LithosError
from guardrail_hub.findings import FindingHistory
from guardrail_hub.lithos_tasks import (
    FINDING_KEY,
    FINDING_TAG,
    Decision,
    McpLithosTasks,
    TaskDraft,
    TaskRef,
    finding_decisions,
    finding_tasks,
)
from guardrail_hub.mcp_answers import LITHOS_RETRY_S, LithosReader
from guardrail_hub.models import DriftReport, RepoEntry, RepoStatus
from guardrail_hub.store import RepoStore
from guardrail_hub.web import STOP_GRACE_S, create_app, serve
from guardrail_hub.web_mcp import HubTools, hub_url

# Eleven branches: complexity 12, accepted below by an exception at its limit.
ROUTE = (
    "def route(x: int) -> int:\n"
    + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(11))
    + "    return -1\n"
)
# Forty branches over 82 lines: both too complex and too long.
SPRAWL = (
    "def sprawl(x: int) -> int:\n"
    + "".join(f"    if x == {i}:\n        x += {i}\n" for i in range(40))
    + "    return x\n"
)
CORE = "src/mini/core.py"
EXCEPTION = """
[[exceptions]]
metric = "function_complexity"
target = "mini.core.route"
limit = 12
reason = "one flat dispatch table"
review = "PR #1"
"""
SPRAWL_COMPLEXITY = "mini|function_complexity|mini.core.sprawl"
MODULE_CYCLE = "cycle:modules:mini.api+mini.core"
URL = "http://hub.test:8600/"


@dataclass
class FakeLithos:
    """What Lithos holds about findings, or an outage."""

    existing: dict[str, TaskRef] = field(default_factory=dict)
    decided: dict[str, Decision] = field(default_factory=dict)
    fail: bool = False
    asked: int = 0

    async def open_tasks(self) -> dict[str, TaskRef]:
        self.asked += 1
        if self.fail:
            raise LithosError("Lithos at http://lithos is unavailable")
        return dict(self.existing)

    async def decisions(self) -> dict[str, Decision]:
        if self.fail:
            raise LithosError("Lithos at http://lithos is unavailable")
        return dict(self.decided)

    async def decision_log(self) -> list[tuple[str, Decision]]:
        if self.fail:
            raise LithosError("Lithos at http://lithos is unavailable")
        return list(self.decided.items())

    async def create(self, draft: TaskDraft) -> TaskRef:
        raise AssertionError("the MCP endpoint never writes to Lithos")


@dataclass(frozen=True)
class Hub:
    tools: HubTools
    lithos: FakeLithos
    store: RepoStore
    config: HubConfig
    repo: Path
    head: str


def _hub(
    root: Path,
    *,
    project: str = "mini-project",
    lithos: bool = True,
    grace: datetime.timedelta = triage.REFACTOR_GRACE,
) -> Hub:
    repo, _ = make_measurable_repo(root)
    files = {
        CORE: ROUTE + "\n\n" + SPRAWL,
        "docs/architecture.toml": mini_architecture(with_store=True) + EXCEPTION,
    }
    commit_files(repo, files, "add a router and a sprawl")
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test", lithos_project=project),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=root / "cache"),
        lithos=LithosConfig(enabled=lithos),
    )
    store = RepoStore(config)
    store.measuring.backfill()
    fake = FakeLithos()
    tools = HubTools(store, fake if lithos else None, URL, grace)
    return Hub(tools, fake, store, config, repo, git(repo, "rev-parse", "HEAD").strip())


@pytest.fixture()
def hub(tmp_path: Path) -> Hub:
    return _hub(tmp_path)


# ── The tools ──────────────────────────────────────────────────────────


def test_a_kit_that_was_not_compared_has_no_version_and_no_list_of_files() -> None:
    report = DriftReport("mini", "1.9.10", "unreadable", unread="checkout not found at /x")

    kit = mcp_answers.kit_payload(report, RepoStatus(present=False))

    # Null, never empty: an empty list would say that no kit file drifted.
    assert (kit["installed"], kit["drifted_files"]) == (None, None)
    assert kit["error"] == "checkout not found at /x"
    assert kit["canonical"] == "1.9.10"


async def test_fleet_status_counts_what_is_open_and_says_which_commit(hub: Hub) -> None:
    status = await hub.tools.fleet_status()

    (mini,) = status["repos"]
    assert status["complete"] is True
    assert status["not_current"] == []
    assert mini["coverage"]["state"] == "current"
    assert mini["coverage"]["measured"] == hub.head
    assert (mini["coverage"]["history_pending"], status["provisional"]) == (0, [])
    assert mini["checkout"] == {"managed": False, "fetched_at": "", "error": ""}
    # sprawl is too long and too complex, and Api -> Store is new; route is accepted.
    assert mini["findings"] == {"open": 3, "accepted": 1, "new": 3, "worsened": 0, "marginal": 0}
    assert mini["clusters"] == {"act": 2, "watch": 0, "decided": 0}
    assert mini["exceptions_needing_decision"] == 1  # route sits at its limit
    assert mini["gates"] == {
        "enforce_new": False,
        "enforce_worsened": False,
        "enforce_new_edges": False,
    }
    assert mini["test_coverage"]["state"] == "missing"
    assert status["lithos"]["state"] == "ok"


async def test_a_note_that_reports_no_file_reads_the_same_in_every_tool(hub: Hub) -> None:
    # An older or hand-made note: the kit's own script refuses to write one.
    note = hub.repo / ".git" / "note.json"
    note.write_text(json.dumps({"format": 1, "files": {}}))
    git(hub.repo, "notes", "--ref", "refs/notes/guardrail/coverage", "add", "--file", str(note))

    (mini,) = (await hub.tools.fleet_status())["repos"]
    cluster = await hub.tools.get_cluster("mini", CORE)

    assert (mini["test_coverage"]["state"], mini["test_coverage"]["note"]) == (
        "invalid",
        "the note reports no file",
    )
    assert cluster["test_coverage"]["state"] == "invalid"
    assert "the note reports no file" in cluster["test_coverage"]["note"]
    assert cluster["test_coverage"]["file"] is None


async def test_fleet_status_says_which_repos_publish_what_their_tests_run(hub: Hub) -> None:
    note = hub.repo / ".git" / "note.json"
    evidence = {"format": 1, "tool": "coverage.py 7.18.0", "tests": "pytest tests/unit"}
    note.write_text(json.dumps({**evidence, "files": {CORE: {"lines": [30, 110]}}}))
    git(hub.repo, "notes", "--ref", "refs/notes/guardrail/coverage", "add", "--file", str(note))

    (mini,) = (await hub.tools.fleet_status())["repos"]

    assert mini["test_coverage"] == {
        "state": "published",
        "commit": hub.head,
        "commits_behind": 0,
        "tool": "coverage.py 7.18.0",
        "tests": "pytest tests/unit",
        "files": 1,
        "note": "",
    }


async def test_the_queue_is_one_cluster_per_file_ranked_worst_first(hub: Hub) -> None:
    queue = await hub.tools.work_queue()

    assert [c["cluster"] for c in queue["clusters"]] == [CORE, "dependencies"]
    core = queue["clusters"][0]
    assert (core["open_findings"], core["accepted_findings"], core["targets"]) == (2, 1, 2)
    assert core["worst"]["target"] == "mini.core.sprawl"
    assert (core["band"], core["status"]) == ("act", "new")
    assert (core["open_tasks"], core["prior_decisions"]) == (0, 0)
    assert (queue["total"], queue["next_after"], queue["below_floor"]) == (2, None, 0)


async def test_every_list_names_the_commit_it_describes_rows_or_not(hub: Hub) -> None:
    queue = await hub.tools.work_queue()
    nothing = await hub.tools.list_findings(path_prefix="src/other/")
    exceptions = await hub.tools.list_exceptions()

    assert nothing["findings"] == []
    for answer in (queue, nothing, exceptions):
        assert answer["measured"] == {"mini": hub.head}


async def test_a_task_on_an_accepted_finding_still_marks_its_file_as_being_worked_on(
    hub: Hub,
) -> None:
    accepted = "mini|function_complexity|mini.core.route"
    hub.lithos.existing[accepted] = TaskRef(id="t-7", title="Revisit the route exception")
    hub.lithos.decided[accepted] = Decision("t-2", "Accept route", "decision: accept", "2026-12-01")

    core = (await hub.tools.work_queue())["clusters"][0]

    assert (core["cluster"], core["worst"]["target"]) == (CORE, "mini.core.sprawl")
    assert (core["open_tasks"], core["prior_decisions"]) == (1, 1)
    assert core["open_findings"] == 2  # ranking still ignores the accepted finding


async def test_the_queue_pages(hub: Hub) -> None:
    first = await hub.tools.work_queue(limit=1)
    second = await hub.tools.work_queue(limit=1, after=first["next_after"])

    assert (first["total"], first["remaining"], first["next_after"]) == (2, 1, f"mini|{CORE}")
    assert [c["cluster"] for c in second["clusters"]] == ["dependencies"]
    assert (second["remaining"], second["next_after"]) == (0, None)


async def test_a_decision_recorded_between_two_pages_skips_nothing(hub: Hub) -> None:
    first = await hub.tools.work_queue(limit=1)
    # The agent decides the file it just read, as the skill tells it to, then pages on.
    _decide(hub, "function_complexity", "function_length")

    second = await hub.tools.work_queue(limit=1, after=first["next_after"])

    assert [c["cluster"] for c in first["clusters"]] == [CORE]
    assert [c["cluster"] for c in second["clusters"]] == ["dependencies"]  # not skipped
    assert (second["total"], second["next_after"]) == (1, None)


async def test_a_cursor_for_a_cluster_that_is_gone_is_refused_with_what_to_do(hub: Hub) -> None:
    with pytest.raises(ToolError, match="Start the queue again without `after`"):
        await hub.tools.work_queue(after="mini|src/mini/gone.py")


async def test_a_cluster_carries_the_evidence_for_its_decision(hub: Hub) -> None:
    cluster = await hub.tools.get_cluster("mini", CORE)

    assert [t["target"] for t in cluster["targets"]] == ["mini.core.sprawl", "mini.core.route"]
    sprawl = cluster["targets"][0]["findings"]
    assert {f["metric"] for f in sprawl} == {"function_complexity", "function_length"}
    assert all(f["since_sha"] == hub.head and f["trend"][-1] == f["value"] for f in sprawl)
    # Where to look in the source, and that nothing in it calls sprawl.
    assert cluster["targets"][0]["function"] == {"line": 27, "params": 1, "callers": 0}
    assert cluster["module"]["component"] == "Core"
    assert cluster["module"]["tier"] == "Core"
    assert cluster["module"]["imported_by_other_components"] == ["mini.api"]
    # How scattered the module already is: context for a decision to split it further.
    assert cluster["module"]["shape"] == {
        "functions_judged": 2,
        "single_caller_functions": 0,
        "forwarding_functions": 0,
        "max_parameters": 1,
        "imported_by_modules": 1,
    }
    # How often it changes, and that nothing here says how much of that was fixes:
    # no subject in this history names its kind, so "no fixes" is marked as unknown.
    assert cluster["hotspot"]["commits"] == 2
    mined = len(git(hub.repo, "log", "--first-parent", "--format=%h").split())
    assert cluster["hotspot"]["fixes"] == {
        "churn": 0.0,
        "commits": 0,
        "share": 0.0,
        "convention": {"prefixed": 0, "commits": mined, "partial": True},
    }
    assert cluster["policy"]["limits"]["function_complexity"] == 10
    assert cluster["source"] == {"path": CORE, "revision": hub.head}
    assert cluster["links"]["repo_page"] == URL + "repos/mini"
    (exception,) = cluster["exceptions"]
    assert (exception["target"], exception["state"]) == ("mini.core.route", "near_limit")
    assert exception["reason"] == "one flat dispatch table"


async def test_a_cluster_says_how_much_of_each_function_the_repo_s_tests_run(hub: Hub) -> None:
    unpublished = await hub.tools.get_cluster("mini", CORE)
    counts = {"line": 27, "lines": [5, 82], "branches": [2, 80]}
    files = {CORE: {"lines": [30, 110], "branches": [10, 102], "functions": {"sprawl": counts}}}
    note = hub.repo / ".git" / "note.json"
    evidence = {"format": 1, "tool": "coverage.py 7.18.0", "tests": "pytest tests/unit"}
    note.write_text(json.dumps({**evidence, "files": files}))
    ref = "refs/notes/guardrail/coverage"
    git(hub.repo, "notes", "--ref", ref, "add", "--file", str(note), hub.head)

    cluster = await hub.tools.get_cluster("mini", CORE)

    # Nothing published reads as unknown, with what to do about it: never as untested.
    assert unpublished["test_coverage"]["state"] == "missing"
    assert "run its tests with coverage" in unpublished["test_coverage"]["note"]
    assert unpublished["targets"][0]["test_coverage"] is None
    assert cluster["test_coverage"] == {
        "state": "measured",
        "commit": hub.head,
        "commits_behind": 0,
        "tool": "coverage.py 7.18.0",
        # Which tests those were: a line they did not run may be run by others.
        "tests": "pytest tests/unit",
        "file": {
            "lines": {"covered": 30, "total": 110},
            "branches": {"covered": 10, "total": 102},
        },
        "note": "",
    }
    sprawl, route = cluster["targets"]
    assert sprawl["test_coverage"] == {
        "lines": {"covered": 5, "total": 82},
        "branches": {"covered": 2, "total": 80},
    }
    # A function the test run did not report has no figures, not zeroes.
    assert route["test_coverage"] is None
    # Coverage is of a file: a cluster that is not one has none.
    assert (await hub.tools.get_cluster("mini", "dependencies"))["test_coverage"] is None


async def test_an_overloaded_function_and_a_property_setter_get_their_own_figures(
    hub: Hub,
) -> None:
    branches = "".join(f"        if x == {i}:\n            return {i}\n" for i in range(11))
    source = (
        "from typing import overload\n\n\n"
        "@overload\ndef pick(x: int) -> int: ...\n"
        "@overload\ndef pick(x: str) -> str: ...\n"
        "def pick(x):\n" + branches.replace("        ", "    ") + "    return x\n\n\n"
        "class Box:\n    @property\n    def v(self) -> int:\n        return 0\n\n"
        "    @v.setter\n    def v(self, x: int) -> None:\n" + branches + "        self._v = x\n"
    )
    commit_files(hub.repo, {CORE: source}, "overloads and a setter")
    hub.store.refresh()
    hub.store.measuring.backfill()
    head = git(hub.repo, "rev-parse", "HEAD").strip()
    measured = await hub.tools.get_cluster("mini", CORE)
    lines = {t["target"]: t["function"]["line"] for t in measured["targets"]}
    implementation, setter = lines["mini.core.pick#3"], lines["mini.core.Box.v#2"]
    # As coverage.py 7.18 reports it: the stubs and the getter under their own lines.
    functions = {
        "pick@5": {"line": 5, "lines": [0, 0]},
        "pick@7": {"line": 7, "lines": [0, 0]},
        "pick": {"line": implementation, "lines": [20, 24]},
        "Box.v": {"line": setter - 4, "lines": [0, 1]},
        f"Box.v@{setter}": {"line": setter, "lines": [3, 23]},
    }
    note = hub.repo / ".git" / "note.json"
    files = {CORE: {"lines": [30, 60], "functions": functions}}
    note.write_text(json.dumps({"format": 1, "tool": "coverage.py 7.18.0", "files": files}))
    git(
        hub.repo,
        "notes",
        "--ref",
        "refs/notes/guardrail/coverage",
        "add",
        "--file",
        str(note),
        head,
    )

    cluster = await hub.tools.get_cluster("mini", CORE)

    tested = {t["target"]: t["test_coverage"] for t in cluster["targets"]}
    assert tested == {
        "mini.core.pick#3": {"lines": {"covered": 20, "total": 24}},
        "mini.core.Box.v#2": {"lines": {"covered": 3, "total": 23}},
    }


async def test_a_cluster_lists_the_decision_records_that_name_its_file(hub: Hub) -> None:
    kept_none = await hub.tools.get_cluster("mini", CORE)
    record = "---\nstatus: accepted\n---\n\n# Routing stays one function\n\n`mini.core` keeps it.\n"
    commit_files(hub.repo, {"docs/adr/0001-routing.md": record}, "record a decision")
    hub.store.measuring.backfill()

    cluster = await hub.tools.get_cluster("mini", CORE)
    other = await hub.tools.get_cluster("mini", "dependencies")

    assert kept_none["decision_records"]["state"] == "absent"
    found = cluster["decision_records"]
    assert (found["state"], found["read"], found["more"]) == ("found", 1, 0)
    (listed,) = found["records"]
    assert (listed["path"], listed["title"], listed["status"]) == (
        "docs/adr/0001-routing.md",
        "Routing stays one function",
        "accepted",
    )
    assert listed["lines"] == [{"line": 7, "kind": "module", "text": "`mini.core` keeps it."}]
    assert other["decision_records"] is None  # not a file


async def test_a_measurement_landing_mid_answer_leaves_the_records_of_the_commit_described(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (hub.repo / CORE).read_text(encoding="utf-8")
    engine = "\n\nclass RoutingEngine:\n    def go(self) -> int:\n        return 1\n"
    record = "# Routing\n\n`RoutingEngine` owns the routes.\n"
    commit_files(
        hub.repo, {CORE: source + engine, "docs/adr/0001-routing.md": record}, "add an engine"
    )
    hub.store.measuring.backfill()
    with_engine = git(hub.repo, "rev-parse", "HEAD").strip()
    commit_files(hub.repo, {CORE: source}, "remove the engine")  # not measured yet
    read, landed = hub.store.findings_history, []

    def then_the_next_commit_lands(entry: RepoEntry) -> FindingHistory | None:
        history = read(entry)
        if not landed:
            landed.append(hub.store.measuring.backfill())
        return history

    monkeypatch.setattr(hub.store, "findings_history", then_the_next_commit_lands)

    cluster = await hub.tools.get_cluster("mini", CORE)

    # One commit throughout: the class the record names is still in the file there.
    assert cluster["coverage"]["measured"] == with_engine
    assert cluster["decision_records"]["state"] == "found"
    assert landed == [1]


async def test_a_measurement_landing_mid_answer_leaves_the_hotspot_of_the_commit_described(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (hub.repo / CORE).read_text(encoding="utf-8")
    branches = "".join(f"    if x == {n}:\n        return {n}\n" for n in range(60))
    tangle = f"\n\ndef tangle(x: int) -> int:\n{branches}    return -1\n"
    commit_files(hub.repo, {CORE: source + tangle}, "a tangle")  # not measured yet
    read, landed = hub.store.findings_history, []

    def then_the_next_commit_lands(entry: RepoEntry) -> FindingHistory | None:
        history = read(entry)
        if not landed:
            landed.append(hub.store.measuring.backfill())
        return history

    monkeypatch.setattr(hub.store, "findings_history", then_the_next_commit_lands)

    cluster = await hub.tools.get_cluster("mini", CORE)
    later = await hub.tools.get_cluster("mini", CORE)

    # One commit throughout: the module's hotspot is sized as the module is.
    module, hotspot = cluster["module"], cluster["hotspot"]
    assert cluster["coverage"]["measured"] == hub.head
    assert (hotspot["max_complexity"], hotspot["sloc"]) == (
        module["max_complexity"],
        module["sloc"],
    )
    grown = later["module"]["max_complexity"]
    assert later["hotspot"]["max_complexity"] == grown > module["max_complexity"]
    assert landed == [1]


def test_a_record_with_an_unquotable_file_name_does_not_fail_the_tool(hub: Hub) -> None:
    """A name that is not UTF-8 reaches Python with lone surrogates, which the
    answer cannot be serialised with: the record is left out, and counted."""
    directory = hub.repo / "docs" / "adr"
    directory.mkdir(parents=True)
    (directory / "0001-plain.md").write_text("# Plain\n\n`mini.core` keeps it.\n")
    with open(os.fsencode(directory) + b"/0002-\xff\xfe.md", "wb") as odd:
        odd.write(b"# Odd\n\n`mini.core` again.\n")
    (directory / "0003-two\nlines.md").write_text("# Split\n\n`mini.core` once more.\n")
    git(hub.repo, "add", "-A")
    git(hub.repo, "commit", "-q", "-m", "records with odd names", "--no-verify")
    hub.store.measuring.backfill()

    with _client(hub) as client:
        params = {"name": "get_cluster", "arguments": {"repo": "mini", "cluster": CORE}}
        result = _rpc(client, "tools/call", params).json()["result"]

    assert result.get("isError") is not True, result["content"][0]["text"]
    found = json.loads(result["content"][0]["text"])["decision_records"]
    assert [record["path"] for record in found["records"]] == ["docs/adr/0001-plain.md"]
    assert found["read"] == 1
    assert "2 left unread" in found["note"]


async def test_the_dependencies_cluster_names_the_imports_behind_each_edge(hub: Hub) -> None:
    cluster = await hub.tools.get_cluster("mini", "dependencies")

    assert [t["target"] for t in cluster["targets"]] == ["Api -> Store"]
    assert cluster["dependencies"] == [
        {"dependency": "Api -> Store", "imports": ["mini.api -> mini.store"]}
    ]
    assert "module" not in cluster


async def test_what_a_ratchet_counts_is_in_the_queue_with_the_evidence_to_decide_it(
    hub: Hub,
) -> None:
    commit_files(
        hub.repo,
        {
            # core imports api back (a cycle), and api and a test use core's private name.
            CORE: "def double(x: int) -> int:\n    from mini.api import handle\n\n"
            + "    return handle(x)\n\n\ndef _twice(x: int) -> int:\n    return 2 * x\n",
            "src/mini/api.py": "from mini.core import _twice, double\n\n\n"
            + "def handle(x: int) -> int:\n    return double(_twice(x))\n",
            "tests/test_core.py": "from mini.core import _twice\n\n\n"
            + "def test_twice() -> None:\n    assert _twice(1) == 2\n",
        },
        "a cycle and two private reaches",
    )
    hub.store.measuring.backfill()

    queue = await hub.tools.work_queue()
    by_id = {c["cluster"]: c for c in queue["clusters"]}
    cycle = await hub.tools.get_cluster("mini", MODULE_CYCLE)
    core = await hub.tools.get_cluster("mini", CORE)

    assert {"cycle:components:Api+Core", MODULE_CYCLE, CORE} <= set(by_id)
    assert by_id[MODULE_CYCLE]["worst"] == {
        "metric": "module_cycle",
        "target": "mini.api + mini.core",
        "value": 2,
        "threshold": None,
        "over": 1.0,
    }
    # The imports that tie the cycle.
    assert cycle["cycle"] == {
        "kind": "modules",
        "members": ["mini.api", "mini.core"],
        "paths": {"mini.api": "src/mini/api.py", "mini.core": CORE},
        "dependencies": [{"imports": ["mini.api -> mini.core", "mini.core -> mini.api"]}],
    }
    assert "module" not in cycle
    components = await hub.tools.get_cluster("mini", "cycle:components:Api+Core")
    assert [d["dependency"] for d in components["cycle"]["dependencies"]] == [
        "Api -> Core",
        "Core -> Api",
    ]
    # Who uses core's private names: one question about core's interface, in core's file.
    assert {t["target"] for t in core["targets"]} == {"mini.core"}
    assert {f["metric"] for t in core["targets"] for f in t["findings"]} == {
        "private_reach",
        "tests_private_import",
    }
    assert core["module"]["private_reaches"] == {
        "from_source": [{"from": "mini.api", "name": "mini.core._twice", "count": 1}],
        "from_tests": [{"from": "tests/test_core.py", "name": "mini.core._twice", "count": 1}],
    }
    draft = (await hub.tools.get_finding("mini", "module_cycle", "mini.api + mini.core"))[
        "task_draft"
    ]
    assert draft["title"] == "mini: Break the module cycle mini.api + mini.core"
    assert "No exception file accepts this" in draft["description"]
    # The fixture declares a budget for component cycles and none for module cycles.
    assert "declares no `[budgets] module_cycles`" in draft["description"]
    held = await hub.tools.get_finding("mini", "component_cycle", "Api + Core")
    assert "`[budgets] component_cycles = 0` holds" in held["task_draft"]["description"]
    # The repo page shows a count with nothing to be over.
    page = TestClient(create_app(hub.config, lambda _: hub.store)).get("/repos/mini").text
    assert "module cycle" in page and "/ None" not in page


async def test_one_import_fewer_can_leave_a_smaller_cycle_and_the_same_count(hub: Hub) -> None:
    def source(*imports: str) -> str:
        lines = [f"    from mini.{name} import {name}_value" for name in imports]
        return "\n".join(["def value() -> int:", *lines, "    return 1", ""])

    def named(name: str, *imports: str) -> str:
        return source(*imports).replace("def value", f"def {name}_value")

    # api <-> core and core <-> store: two loops, one group whose members all reach each other.
    tangled = {
        "src/mini/api.py": named("api", "core"),
        CORE: named("core", "api", "store"),
        "src/mini/store.py": named("store", "core"),
    }
    commit_files(hub.repo, tangled, "two loops through core")
    hub.store.measuring.backfill()
    both = await hub.tools.get_cluster("mini", "cycle:modules:mini.api+mini.core+mini.store")
    commit_files(hub.repo, {"src/mini/api.py": named("api")}, "api no longer imports core")
    hub.store.measuring.backfill()
    after = await hub.tools.work_queue()

    assert both["cycle"]["dependencies"] == [
        {
            "imports": [
                "mini.api -> mini.core",
                "mini.core -> mini.api",
                "mini.core -> mini.store",
                "mini.store -> mini.core",
            ]
        }
    ]
    # One of the four imports is gone and there is still one module cycle: a smaller one,
    # which is a new finding under its remaining members.
    cycles = [c["cluster"] for c in after["clusters"] if c["cluster"].startswith("cycle:modules:")]
    assert cycles == ["cycle:modules:mini.core+mini.store"]


async def test_a_size_finding_and_a_reach_in_one_file_are_two_tasks(hub: Hub) -> None:
    reached = {
        CORE: ROUTE + "\n\n" + SPRAWL + "\n\ndef _twice(x: int) -> int:\n    return 2 * x\n",
        "src/mini/api.py": "from mini.core import _twice\n\n\n"
        + "def handle(x: int) -> int:\n    return _twice(x)\n",
        "tests/test_core.py": "from mini.core import _twice\n\n\n"
        + "def test_twice() -> None:\n    assert _twice(1) == 2\n",
    }
    commit_files(hub.repo, reached, "api and a test use a private name of core")
    hub.store.measuring.backfill()
    reach, tests_import = "mini|private_reach|mini.core", "mini|tests_private_import|mini.core"

    size = (await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl"))[
        "task_draft"
    ]

    # The draft that offers an exception file covers the other size finding, not the reaches.
    assert size["metadata"]["guardrail_covers"] == ["mini|function_length|mini.core.sprawl"]
    assert "Not covered: 2 more in this file ask a different question" in size["description"]
    assert "`mini.core` private_reach" in size["description"]

    # That task completed as an accept, with the reach added to what it lists by hand.
    listed = [*size["metadata"]["guardrail_covers"], reach]
    task = {
        "id": "t-1",
        "title": "Accept sprawl",
        "outcome": "decision: accept",
        "resolved_at": "2999-01-01T00:00:00Z",
        "metadata": {**size["metadata"], "guardrail_covers": listed},
    }
    hub.lithos.decided.update(finding_decisions({"tasks": [task]}))
    queue = await hub.tools.work_queue()
    found = await hub.tools.get_finding("mini", "private_reach", "mini.core")

    (core,) = [c for c in queue["clusters"] if c["cluster"] == CORE]
    assert core["undecided_findings"] == 2
    assert core["worst"]["metric"] in ("private_reach", "tests_private_import")
    assert found["finding"]["decision_state"] == "inapplicable"
    assert found["finding"]["prior_decision"]["about"] == SPRAWL_COMPLEXITY
    # The reaches get a task of their own, which covers both of them and no size finding.
    assert found["task_draft"]["metadata"]["guardrail_covers"] == [tests_import]
    assert "Not covered" not in found["task_draft"]["description"]

    own = {
        **task,
        "id": "t-2",
        "outcome": "decision: leave",
        "resolved_at": "2999-01-02T00:00:00Z",
        "metadata": found["task_draft"]["metadata"],
    }
    hub.lithos.decided.update(finding_decisions({"tasks": [task, own]}))

    assert CORE not in [c["cluster"] for c in (await hub.tools.work_queue())["clusters"]]


async def test_findings_filter_and_leave_accepted_ones_out_by_default(hub: Hub) -> None:
    every = await hub.tools.list_findings()
    complexity = await hub.tools.list_findings(metric="function_complexity", include_accepted=True)
    elsewhere = await hub.tools.list_findings(path_prefix="src/other/")

    assert every["total"] == 3
    assert "trend" not in every["findings"][0]  # a list row is compact
    assert {f["target"] for f in complexity["findings"]} == {"mini.core.sprawl", "mini.core.route"}
    assert elsewhere["findings"] == []


async def test_a_finding_comes_with_a_task_draft_the_agent_files_itself(hub: Hub) -> None:
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")

    draft = found["task_draft"]
    assert "agent" not in draft  # the agent adds its own id
    assert draft["metadata"][FINDING_KEY] == SPRAWL_COMPLEXITY
    assert draft["metadata"]["project"] == "mini-project"
    assert {FINDING_TAG, "project:mini-project"} <= set(draft["tags"])
    assert URL + "repos/mini" in draft["description"]
    assert found["finding"]["task"] is None


async def test_an_open_task_is_reported_instead_of_a_second_draft(hub: Hub) -> None:
    hub.lithos.existing[SPRAWL_COMPLEXITY] = TaskRef(id="t-9", title="Reduce sprawl")

    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")
    queue = await hub.tools.work_queue()

    assert found["finding"]["task"] == {"id": "t-9", "title": "Reduce sprawl"}
    assert found["task_draft"] is None
    assert queue["clusters"][0]["open_tasks"] == 1


async def test_a_recorded_decision_travels_with_the_finding(hub: Hub) -> None:
    hub.lithos.decided[SPRAWL_COMPLEXITY] = Decision(
        id="t-3",
        title="Reduce sprawl",
        outcome="decision: leave - one cohesive table",
        resolved_at="2026-12-01T10:00:00Z",
    )

    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")
    queue = await hub.tools.work_queue()

    assert found["finding"]["prior_decision"]["outcome"] == "decision: leave - one cohesive table"
    assert found["task_draft"] is not None  # a decision can be revisited: no open task
    assert queue["clusters"][0]["prior_decisions"] == 1


def _decide(hub: Hub, *metrics: str, when: str = "2999-01-01T00:00:00Z") -> None:
    for metric in metrics:
        hub.lithos.decided[f"mini|{metric}|mini.core.sprawl"] = Decision(
            id=f"t-{metric}", title="Leave sprawl", outcome="decision: leave", resolved_at=when
        )


async def test_a_refactor_decided_and_never_merged_returns_to_the_queue_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fixture's commits are dated, so that a task can be older than the grace period.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00+00:00")
    hub = _hub(tmp_path)

    def decide(verdict: str) -> None:
        for metric in ("function_complexity", "function_length"):
            hub.lithos.decided[f"mini|{metric}|mini.core.sprawl"] = Decision(
                id="t-5",
                title="Split sprawl",
                outcome=f"decision: {verdict}\nevidence: pull request 12",
                resolved_at="2026-02-02T00:00:00Z",
                verdict=verdict,
                created_at="2026-02-01T00:00:00Z",
            )

    decide("leave")
    left = await hub.tools.work_queue()
    decide("refactor")
    queue = await hub.tools.work_queue()
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")

    assert (left["clusters"], left["decided"]) == ([], 1)
    assert [c["cluster"] for c in queue["clusters"]] == [CORE] and queue["decided"] == 0
    assert found["finding"]["decision_state"] == "not_landed"
    # The old task comes back with it, so the next agent checks its pull request first.
    assert found["finding"]["prior_decision"]["id"] == "t-5"
    assert found["finding"]["prior_decision"]["verdict"] == "refactor"
    assert "pull request 12" in found["finding"]["prior_decision"]["outcome"]


async def test_the_grace_period_the_hub_was_given_decides_when_a_refactor_is_overdue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00+00:00")
    hub = _hub(tmp_path, grace=datetime.timedelta(days=3650))
    for metric in ("function_complexity", "function_length"):
        hub.lithos.decided[f"mini|{metric}|mini.core.sprawl"] = Decision(
            id="t-5",
            title="Split sprawl",
            outcome="decision: refactor",
            resolved_at="2026-02-02T00:00:00Z",
            verdict="refactor",
            created_at="2026-02-01T00:00:00Z",
        )

    queue = await hub.tools.work_queue()
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")

    assert (queue["clusters"], queue["decided"]) == ([], 1)
    assert found["finding"]["decision_state"] == "stands"


async def test_a_cluster_with_a_standing_decision_leaves_the_queue_and_the_counts(
    hub: Hub,
) -> None:
    _decide(hub, "function_complexity", "function_length")

    queue = await hub.tools.work_queue()
    everything = await hub.tools.work_queue(include_decided=True)
    status = await hub.tools.fleet_status()
    cluster = await hub.tools.get_cluster("mini", CORE)

    assert [c["cluster"] for c in queue["clusters"]] == ["dependencies"]
    assert queue["decided"] == 1
    assert {c["cluster"]: c["band"] for c in everything["clusters"]} == {
        CORE: "decided",
        "dependencies": "act",
    }
    # The fleet's counts and the queue are the same answer.
    assert status["repos"][0]["clusters"] == {"act": 1, "watch": 0, "decided": 1}
    assert cluster["band"] == "decided"


async def test_a_decision_older_than_the_code_or_covering_half_of_it_decides_nothing(
    hub: Hub,
) -> None:
    _decide(hub, "function_complexity", "function_length", when="2020-01-01T00:00:00Z")
    stale = await hub.tools.work_queue()

    hub.lithos.decided.clear()
    _decide(hub, "function_complexity")  # the length finding is still undecided
    partial = await hub.tools.work_queue()

    assert [c["cluster"] for c in stale["clusters"]] == [CORE, "dependencies"]
    assert [c["cluster"] for c in partial["clusters"]] == [CORE, "dependencies"]
    assert stale["decided"] == partial["decided"] == 0
    # What is left to decide is named: the half that was decided is not the worst.
    core = partial["clusters"][0]
    assert (core["open_findings"], core["undecided_findings"]) == (2, 1)
    assert core["worst"]["metric"] == "function_length"


async def test_one_task_for_a_file_covers_every_finding_still_to_decide(hub: Hub) -> None:
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")
    draft = found["task_draft"]

    assert draft["metadata"][FINDING_KEY] == SPRAWL_COMPLEXITY
    assert draft["metadata"]["guardrail_covers"] == ["mini|function_length|mini.core.sprawl"]
    assert "also covers" in draft["description"] and "function_length" in draft["description"]
    assert found["finding"]["decision_state"] == "none"
    # What each finding measures now travels with the task: the later comparison.
    assert draft["metadata"]["guardrail_values"] == {
        SPRAWL_COMPLEXITY: 41,
        "mini|function_length|mini.core.sprawl": 82,
    }

    # Lithos lists that one task, completed: the hub reads it for both findings.
    task = {
        "id": "t-9",
        "title": "Leave sprawl",
        "outcome": "decision: leave",
        "resolved_at": "2999-01-01T00:00:00Z",
        "metadata": draft["metadata"],
    }
    hub.lithos.decided.update(finding_decisions({"tasks": [task]}))
    queue = await hub.tools.work_queue()
    again = await hub.tools.get_finding("mini", "function_length", "mini.core.sprawl")

    assert [c["cluster"] for c in queue["clusters"]] == ["dependencies"]
    assert again["finding"]["decision_state"] == "stands"
    assert again["finding"]["prior_decision"]["id"] == "t-9"
    assert again["finding"]["prior_decision"]["value"] == 82


async def test_a_draft_for_an_accepted_finding_does_not_forbid_the_exceptions_it_covers(
    hub: Hub,
) -> None:
    # route's complexity is accepted with room to spare, so no exception decision is
    # pending; the same task covers sprawl's two open findings.
    roomy = mini_architecture(with_store=True) + EXCEPTION.replace("limit = 12", "limit = 14")
    commit_files(hub.repo, {"docs/architecture.toml": roomy}, "give route some room")
    hub.store.measuring.backfill()
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.route")
    draft = found["task_draft"]

    assert found["finding"]["accepted"] is True
    assert "mini|function_length|mini.core.sprawl" in draft["metadata"]["guardrail_covers"]
    assert "one exception per metric and target" in draft["description"]
    assert "exception per target" not in draft["description"]


async def test_one_task_covering_two_findings_is_counted_once(hub: Hub) -> None:
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")
    task = {"id": "t-9", "title": "Sprawl", "metadata": found["task_draft"]["metadata"]}

    hub.lithos.existing.update(finding_tasks({"tasks": [task]}))
    while_open = (await hub.tools.work_queue())["clusters"][0]
    hub.lithos.existing.clear()
    done = {**task, "outcome": "decision: leave", "resolved_at": "2999-01-01T00:00:00Z"}
    hub.lithos.decided.update(finding_decisions({"tasks": [done]}))
    (core,) = [
        c
        for c in (await hub.tools.work_queue(include_decided=True))["clusters"]
        if c["band"] == "decided"
    ]

    assert while_open["open_findings"] == 2
    assert (while_open["open_tasks"], while_open["prior_decisions"]) == (1, 0)
    assert (core["open_tasks"], core["prior_decisions"]) == (0, 1)


async def test_a_task_recorded_at_a_lower_value_no_longer_decides_the_finding(hub: Hub) -> None:
    # Decided when sprawl measured 14, in a year the history kept does not reach.
    hub.lithos.decided[SPRAWL_COMPLEXITY] = Decision(
        id="t-3", title="Sprawl", outcome="leave", resolved_at="2999-01-01T00:00:00Z", value=14
    )
    later = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")

    hub.lithos.decided[SPRAWL_COMPLEXITY] = Decision(
        id="t-3", title="Sprawl", outcome="leave", resolved_at="2020-01-01T00:00:00Z", value=14
    )
    earlier = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")

    assert later["finding"]["decision_state"] == "stands"  # recorded after the rise
    assert earlier["finding"]["decision_state"] == "grew"  # 14 then, 41 now
    assert earlier["finding"]["history_from"] is not None


async def test_a_draft_covers_only_as_many_findings_as_the_hub_reads_back(hub: Hub) -> None:
    branches = "".join(f"    if x == {i}: return {i}\n" for i in range(11))  # short: no long file
    many = "\n\n".join(f"def f{n}(x: int) -> int:\n{branches}    return -1" for n in range(53))
    commit_files(hub.repo, {"src/mini/many.py": many + "\n"}, "fifty-three dispatch tables")
    hub.store.measuring.backfill()

    found = await hub.tools.get_finding("mini", "function_complexity", "mini.many.f0")
    draft = found["task_draft"]
    covers = draft["metadata"]["guardrail_covers"]
    task = {"id": "t-1", "title": "Many", "metadata": draft["metadata"]}

    assert len(covers) == 50  # 52 others in the file
    assert len(draft["metadata"]["guardrail_values"]) == 51
    assert draft["description"].count("\n- `mini.many.f") == 50
    assert "2 more in this file are not covered" in draft["description"]
    # The hub reads back exactly what the draft promised.
    assert set(finding_tasks({"tasks": [task]})) == {
        "mini|function_complexity|mini.many.f0",
        *covers,
    }


def test_what_a_task_covers_is_untrusted_and_bounded() -> None:
    task = _task("t-1", "2026-12-01T00:00:00Z")
    task["metadata"]["guardrail_covers"] = ["r|function_length|pkg.f", 7, None, *["x"] * 80]

    decided = finding_decisions({"tasks": [task]})

    assert "r|function_length|pkg.f" in decided
    assert all(isinstance(key, str) for key in decided)
    assert finding_decisions({"tasks": [{**task, "metadata": {"guardrail_covers": ["a"]}}]}) == {}


async def test_lithos_down_reads_as_unknown_never_as_no_tasks(hub: Hub) -> None:
    hub.lithos.fail = True

    queue = await hub.tools.work_queue()
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")

    assert queue["lithos"]["state"] == "unavailable"
    assert "could not be asked" in queue["lithos"]["note"]
    assert queue["clusters"][0]["open_tasks"] is None
    assert queue["clusters"][0]["prior_decisions"] is None
    assert found["task_draft"] is None  # nothing to file blind: a task may exist
    assert len(queue["clusters"]) == 2  # the findings themselves still answer


async def test_an_outage_is_not_waited_out_on_every_call_and_ends_when_lithos_is_back() -> None:
    fake, now = FakeLithos(fail=True), [0.0]
    reader = LithosReader(fake, clock=lambda: now[0])

    first, second = await reader.view(), await reader.view()
    fake.fail = False
    still_backing_off = await reader.view()
    now[0] = LITHOS_RETRY_S
    back = await reader.view()
    fake.existing[SPRAWL_COMPLEXITY] = TaskRef(id="t-1", title="just filed")
    fresh = await reader.view()

    assert (first.state, second.state, still_backing_off.state) == ("unavailable",) * 3
    assert back.state == "ok"
    assert fake.asked == 3  # the outage once, then twice more: an answer is never reused
    assert SPRAWL_COMPLEXITY in fresh.open


async def test_without_lithos_or_a_project_there_is_no_draft(tmp_path: Path) -> None:
    off = _hub(tmp_path / "off", lithos=False)
    unmapped = _hub(tmp_path / "unmapped", project="")

    for hub in (off, unmapped):
        found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")
        assert found["task_draft"] is None
    assert (await off.tools.work_queue())["lithos"]["state"] == "disabled"


async def test_exceptions_list_with_their_state_and_filter_to_decisions(hub: Hub) -> None:
    listed = await hub.tools.list_exceptions(needs_decision=True)

    (row,) = listed["exceptions"]
    assert (row["repo"], row["state"], row["value"], row["limit"]) == ("mini", "near_limit", 12, 12)
    assert row["blocks_pull_requests"] is False  # the repo does not set enforce_worsened
    assert listed["complete"] is True


async def test_an_exception_limit_blocks_only_where_the_repo_enforces_worsening(
    hub: Hub,
) -> None:
    enforcing = mini_architecture(with_store=True).replace(
        "[budgets]", "[review]\nenforce_worsened = true\n\n[budgets]"
    )
    commit_files(hub.repo, {"docs/architecture.toml": enforcing + EXCEPTION}, "enforce worsening")
    hub.store.measuring.backfill()

    (row,) = (await hub.tools.list_exceptions())["exceptions"]

    assert row["blocks_pull_requests"] is True


async def test_policy_names_the_thresholds_gates_and_kit_state(hub: Hub) -> None:
    policy = await hub.tools.repo_policy("mini")

    assert policy["limits"] == {
        "function_complexity": 10,
        "function_length": 75,
        "module_lines": 800,
    }
    assert set(policy["gates"]) == {"enforce_new", "enforce_worsened", "enforce_new_edges"}
    (budget,) = policy["budgets"]
    assert budget == {
        "key": "component_cycles",
        "limit": 0,
        "actual": 0,
        "state": "ok",
        "policy": "invariant",
        "note": "",  # says what to delete when the kit has removed the key
    }
    assert policy["exceptions"] == 1
    assert policy["seam_modules"] == {}  # the fixture declares no multi-file module
    assert policy["kit"]["canonical"]
    assert policy["kit"]["drifted_files"]  # the fixture repo never had the kit applied
    assert policy["kit"]["read_from"] == {
        "managed": False,
        "branch": "main",
        "head": hub.head,
        "dirty": False,
    }


async def test_kit_state_read_from_an_edited_working_copy_says_so(hub: Hub) -> None:
    (hub.repo / "src/mini/scratch.py").write_text("X = 1\n")  # uncommitted

    policy = await hub.tools.repo_policy("mini")

    assert policy["coverage"]["measured"] == hub.head
    assert policy["kit"]["read_from"]["dirty"] is True


async def test_source_is_read_at_the_measured_commit_in_bounded_slices(hub: Hub) -> None:
    commit_files(hub.repo, {CORE: "# rewritten since\n"}, "rewrite, not measured yet")

    source = await hub.tools.get_source("mini", CORE, start=2, limit=2)

    assert source["revision"] == hub.head  # the code the numbers were taken from
    assert (source["start"], source["end"]) == (2, 3)
    assert source["text"] == "    if x == 0:\n        return 0"
    assert source["total_lines"] > 80


@pytest.mark.parametrize("path", ["../outside.txt", ".git/config", "/etc/passwd", "missing.py"])
async def test_source_outside_the_project_is_refused_with_a_reason(hub: Hub, path: str) -> None:
    with pytest.raises(ToolError, match="cannot read"):
        await hub.tools.get_source("mini", path)


async def test_source_stays_at_the_cluster_s_revision_when_the_hub_measures_a_newer_one(
    hub: Hub,
) -> None:
    cluster = await hub.tools.get_cluster("mini", CORE)
    commit_files(hub.repo, {CORE: "# rewritten since\n"}, "rewrite")
    newer = git(hub.repo, "rev-parse", "HEAD").strip()
    hub.store.measuring.backfill()  # the hub now describes the rewrite

    pinned = await hub.tools.get_source("mini", **cluster["source"], limit=1)
    second_page = await hub.tools.get_source("mini", **cluster["source"], start=2, limit=1)
    unpinned = await hub.tools.get_source("mini", CORE)

    assert pinned["text"] == "def route(x: int) -> int:"  # the code the findings describe
    assert second_page["text"] == "    if x == 0:"
    assert (pinned["revision"], pinned["measured"]) == (hub.head, newer)  # and it says so
    assert (unpinned["revision"], unpinned["text"]) == (newer, "# rewritten since")


async def test_a_revision_the_repo_does_not_have_is_refused(hub: Hub) -> None:
    with pytest.raises(ToolError, match="cannot read"):
        await hub.tools.get_source("mini", CORE, revision="f" * 40)
    with pytest.raises(ToolError, match="invalid revision"):
        await hub.tools.get_source("mini", CORE, revision="--output=/tmp/x")


async def test_a_binary_file_is_refused_as_not_text(hub: Hub) -> None:
    (hub.repo / "src/mini/logo.bin").write_bytes(b"\x89PNG\xff\xfe\x00")
    git(hub.repo, "add", "-A")
    git(hub.repo, "commit", "-q", "-m", "add a binary")
    hub.store.measuring.backfill()

    with pytest.raises(ToolError, match="not a text file"):
        await hub.tools.get_source("mini", "src/mini/logo.bin")


async def test_a_newer_unmeasured_commit_makes_every_answer_say_so(hub: Hub) -> None:
    commit_files(hub.repo, {"src/mini/extra.py": "X = 1\n"}, "not measured yet")
    newest = git(hub.repo, "rev-parse", "HEAD").strip()

    queue = await hub.tools.work_queue()
    found = await hub.tools.get_finding("mini", "function_complexity", "mini.core.sprawl")

    assert queue["complete"] is False
    (behind,) = queue["not_current"]
    assert (behind["state"], behind["head"], behind["measured"]) == ("behind", newest, hub.head)
    assert found["coverage"]["state"] == "behind"
    assert found["task_draft"] is None  # the finding may already be gone


async def test_a_repo_whose_history_is_still_being_measured_is_current_and_provisional(
    tmp_path: Path,
) -> None:
    # What a kit release leaves for the first minutes: each repo's newest commit, no more.
    repo, (_, _, head) = make_measurable_repo(tmp_path)
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    measure.measure(config.measure.dir, config.repos[0], head)
    tools = HubTools(RepoStore(config), None, URL)

    status = await tools.fleet_status()
    queue = await tools.work_queue()

    (mini,) = status["repos"]
    # Current, and still not a complete answer: the dependency this commit
    # added reads as standing until an older commit is measured, so it is in
    # no list yet.
    assert (status["complete"], status["not_current"]) == (False, [])
    assert (queue["complete"], mini["findings"]["open"]) == (False, 0)
    assert (mini["coverage"]["state"], mini["coverage"]["history_pending"]) == ("current", 2)
    assert mini["coverage"]["note"].startswith("2 mainline commits still to measure")
    # Every answer names it, so "nothing new" is not read out of a history not yet measured.
    assert [c["repo"] for c in status["provisional"]] == ["mini"]
    assert [c["history_pending"] for c in queue["provisional"]] == [2]
    # Asked for by name, the dependency is "not seen yet", never "not there".
    with pytest.raises(ToolError, match="2 mainline commits still to measure"):
        await tools.get_finding("mini", "component_edge", "Api -> Store")
    with pytest.raises(ToolError, match="2 mainline commits still to measure"):
        await tools.get_cluster("mini", "dependencies")


async def test_an_unmeasured_repo_is_incomplete_not_clean(tmp_path: Path) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    tools = HubTools(RepoStore(config), None, URL)

    status = await tools.fleet_status()
    queue = await tools.work_queue()

    assert status["complete"] is False
    assert status["repos"][0]["coverage"]["state"] == "unmeasured"
    # All three commits are still to measure, and the count says so from the start.
    assert status["repos"][0]["coverage"]["history_pending"] == 3
    assert status["provisional"] == []  # "unmeasured" is the stronger word for it
    assert queue["clusters"] == []
    assert queue["not_current"][0]["note"].startswith("no hub measurement yet")
    with pytest.raises(ToolError, match="no hub measurement yet"):  # not "it is gone"
        await tools.get_cluster("mini", CORE)
    with pytest.raises(ToolError, match="no hub measurement yet"):
        await tools.get_finding("mini", "function_complexity", "mini.core.sprawl")
    assert (await tools.get_source("mini", CORE))["coverage"] == "unmeasured"
    decided = await tools.decision_outcomes()
    assert [c["history_pending"] for c in decided["not_current"]] == [3]


async def test_a_fleet_keeps_each_repo_s_answer_with_its_own_coverage(tmp_path: Path) -> None:
    measured, _ = make_measurable_repo(tmp_path / "a")
    commit_files(measured, {CORE: SPRAWL}, "add a sprawl")
    unmeasured, _ = make_measurable_repo(tmp_path / "b")
    invalid, _ = make_measurable_repo(tmp_path / "c")
    broken = mini_architecture(with_store=True) + '\n[review]\nfunction_length = "75"\n'
    commit_files(invalid, {CORE: SPRAWL, "docs/architecture.toml": broken}, "break the policy")
    config = HubConfig(
        repos=(
            RepoEntry(name="measured", path=measured),
            RepoEntry(name="unmeasured", path=unmeasured),
            RepoEntry(name="invalid", path=invalid),
        ),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    store = RepoStore(config)
    store.measuring.backfill("measured")
    store.measuring.backfill("invalid")
    tools = HubTools(store, None, URL)

    status = await tools.fleet_status()
    queue = await tools.work_queue()
    exceptions = await tools.list_exceptions()
    policy = await tools.repo_policy("unmeasured")

    states = {r["repo"]: r["coverage"]["state"] for r in status["repos"]}
    assert states == {"measured": "current", "unmeasured": "unmeasured", "invalid": "invalid"}
    opened = {r["repo"]: r["findings"]["open"] for r in status["repos"]}
    assert opened == {"measured": 3, "unmeasured": 0, "invalid": 0}
    assert status["complete"] is False
    assert [c["repo"] for c in status["not_current"]] == ["unmeasured", "invalid"]
    assert {c["repo"] for c in queue["clusters"]} == {"measured"}
    assert [c["repo"] for c in queue["not_current"]] == ["unmeasured", "invalid"]
    assert (exceptions["complete"], exceptions["exceptions"]) == (False, [])
    assert (policy["coverage"]["state"], policy["limits"]) == ("unmeasured", {})
    with pytest.raises(ToolError, match="policy cannot be applied"):
        await tools.get_cluster("invalid", CORE)


async def test_a_malformed_seams_setting_is_reported_not_raised_by_the_policy_tool(
    tmp_path: Path,
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    malformed = mini_architecture(with_store=True) + '\n[seams]\nmodules = ["mini.core"]\n'
    commit_files(repo, {"docs/architecture.toml": malformed}, "a list where a table belongs")
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    store = RepoStore(config)
    store.measuring.backfill()

    policy = await HubTools(store, None, URL).repo_policy("mini")

    # The tool an agent uses to see what is wrong must not be what breaks.
    assert policy["coverage"]["state"] == "invalid"
    assert "[seams.modules] must be a table" in policy["coverage"]["note"]
    assert policy["seam_modules"] == {}


async def test_unknown_names_are_refused_with_what_exists(hub: Hub) -> None:
    with pytest.raises(ToolError, match="the hub knows: mini"):
        await hub.tools.work_queue(repo="nope")
    with pytest.raises(ToolError, match=r"no cluster 'src/nope\.py'"):
        await hub.tools.get_cluster("mini", "src/nope.py")
    with pytest.raises(ToolError, match="no finding"):
        await hub.tools.get_finding("mini", "function_complexity", "mini.core.gone")


# ── Over the wire ──────────────────────────────────────────────────────

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def _rpc(client: TestClient, method: str, params: dict[str, Any] | None = None) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", headers=HEADERS, json=body)


def _client(hub: Hub) -> TestClient:
    app = create_app(hub.config, lambda config: hub.store, lambda config: hub.lithos)
    return TestClient(app, base_url="http://127.0.0.1:8600")  # the hub's bind address


# ── Decision outcomes ──────────────────────────────────────────────────


async def test_outcomes_count_what_was_decided_per_metric_and_what_became_of_it(
    hub: Hub,
) -> None:
    late = "2999-01-01T00:00:00Z"
    hub.lithos.decided = {
        SPRAWL_COMPLEXITY: Decision(
            "t-1", "Leave sprawl", "decision: leave", late, verdict="leave", alert="unhelpful"
        ),
        "mini|function_length|mini.core.sprawl": Decision("t-2", "Sprawl", "we talked", late),
        "mini|function_complexity|mini.core.gone": Decision(
            "t-3", "Split gone", "decision: refactor", late, value=9, verdict="refactor"
        ),
    }

    answer = await hub.tools.decision_outcomes()

    complexity, length = answer["by_metric"]
    assert (answer["tasks"], answer["findings"], answer["left_out"]) == (3, 3, 0)
    assert (answer["complete"], answer["measured"]) == (True, {"mini": hub.head})
    assert answer["lithos"]["state"] == "ok"
    assert (complexity["metric"], complexity["decided"], complexity["small_sample"]) == (
        "function_complexity",
        2,
        True,
    )
    assert complexity["verdicts"]["leave"] == {
        "count": 1,
        "held": {"stands": 1},
        "over": {"unrated": 1},
        "alerts": {"unhelpful": 1},
    }
    assert complexity["verdicts"]["refactor"] == {
        "count": 1,
        "held": {"resolved": 1},
        "over": {"unrated": 1},  # its value is what the change left, not what was decided
        "alerts": {"unrecorded": 1},
    }
    assert complexity["alerts"] == {"unhelpful": 1, "unrecorded": 1}
    # An outcome that names no decision is counted, not dropped.
    assert length["verdicts"]["unreadable"]["count"] == 1
    assert [r["repo"] for r in answer["by_repo"]] == ["mini"]
    assert (answer["not_held"], answer["not_held_total"]) == ([], 0)


async def test_outcomes_list_the_decisions_that_did_not_hold(hub: Hub) -> None:
    # The finding appeared with the last commit: a decision recorded before it grew.
    hub.lithos.decided[SPRAWL_COMPLEXITY] = Decision(
        "t-1", "Leave sprawl", "decision: leave", "2000-01-01T00:00:00Z", verdict="leave"
    )

    answer = await hub.tools.decision_outcomes("mini")

    (failed,) = answer["not_held"]
    assert (failed["target"], failed["verdict"], failed["held"], failed["task"]) == (
        "mini.core.sprawl",
        "leave",
        "grew",
        "t-1",
    )


async def test_outcomes_say_how_many_did_not_hold_when_they_list_fewer(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_ago = "2000-01-01T00:00:00Z"
    hub.lithos.decided = {
        SPRAWL_COMPLEXITY: Decision("t-1", "", "decision: leave", long_ago, verdict="leave"),
        "mini|function_length|mini.core.sprawl": Decision(
            "t-2", "", "decision: leave", long_ago, verdict="leave"
        ),
    }
    monkeypatch.setattr(mcp_answers, "NOT_HELD_SHOWN", 1)

    answer = await hub.tools.decision_outcomes()

    assert (len(answer["not_held"]), answer["not_held_total"]) == (1, 2)


async def test_outcomes_for_one_repo_are_as_complete_as_that_repo(tmp_path: Path) -> None:
    measured, _ = make_measurable_repo(tmp_path / "a")
    unmeasured, _ = make_measurable_repo(tmp_path / "b")
    config = HubConfig(
        repos=(
            RepoEntry(name="measured", path=measured),
            RepoEntry(name="unmeasured", path=unmeasured),
        ),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
        lithos=LithosConfig(enabled=True),
    )
    store = RepoStore(config)
    store.measuring.backfill("measured")
    tools = HubTools(store, FakeLithos(), URL)

    one = await tools.decision_outcomes("measured")
    other = await tools.decision_outcomes("unmeasured")
    fleet = await tools.decision_outcomes()

    assert (one["complete"], one["not_current"]) == (True, [])
    assert list(one["measured"]) == ["measured"]
    assert [c["repo"] for c in other["not_current"]] == ["unmeasured"]
    assert (fleet["complete"], [c["repo"] for c in fleet["not_current"]]) == (
        False,
        ["unmeasured"],
    )


async def test_outcomes_are_null_not_zero_when_lithos_cannot_be_asked(hub: Hub) -> None:
    hub.lithos.fail = True

    answer = await hub.tools.decision_outcomes()

    assert answer["lithos"]["state"] == "unavailable"
    assert answer["measured"] == {"mini": hub.head}
    for name in mcp_answers.OUTCOME_KEYS:
        assert answer[name] is None


async def test_outcomes_keep_one_repo_s_decisions_and_refuse_an_unknown_repo(hub: Hub) -> None:
    hub.lithos.decided = {
        SPRAWL_COMPLEXITY: Decision("t-1", "", "decision: leave", "2999-01-01T00:00:00Z"),
        "elsewhere|function_length|a.b": Decision("t-2", "", "decision: leave", "2999-01-01"),
    }

    answer = await hub.tools.decision_outcomes("mini")

    assert (answer["findings"], answer["left_out"]) == (1, 1)
    with pytest.raises(ToolError, match="unknown repo"):
        await hub.tools.decision_outcomes("elsewhere")


def test_the_endpoint_lists_read_only_tools_with_readable_descriptions(hub: Hub) -> None:
    with _client(hub) as client:
        tools = _rpc(client, "tools/list").json()["result"]["tools"]

    assert [t["name"] for t in tools] == [
        "fleet_status",
        "work_queue",
        "get_cluster",
        "list_findings",
        "get_finding",
        "list_exceptions",
        "repo_policy",
        "decision_outcomes",
        "get_source",
    ]
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    assert all("\n    " not in t["description"] for t in tools)  # docstrings arrive dedented
    assert "outputSchema" not in tools[0]  # one JSON text block, not the answer twice


def test_a_tool_call_over_http_answers_with_json(hub: Hub) -> None:
    with _client(hub) as client:
        params = {"name": "work_queue", "arguments": {"repo": "mini", "limit": 1}}
        result = _rpc(client, "tools/call", params).json()["result"]

    answer = json.loads(result["content"][0]["text"])
    assert result.get("isError") is not True
    assert answer["clusters"][0]["cluster"] == CORE
    assert "structuredContent" not in result


def test_a_refusal_over_http_tells_the_agent_why(hub: Hub) -> None:
    with _client(hub) as client:
        params = {"name": "work_queue", "arguments": {"repo": "nope"}}
        result = _rpc(client, "tools/call", params).json()["result"]

    assert result["isError"] is True
    assert "the hub knows: mini" in result["content"][0]["text"]


def test_a_loopback_hub_refuses_a_request_sent_to_another_host_name(hub: Hub) -> None:
    with _client(hub) as client:
        headers = {**HEADERS, "host": "hub.evil.example"}  # DNS rebinding
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        refused = client.post("/mcp", headers=headers, json=body)

    assert 400 <= refused.status_code < 500


def test_the_dashboard_still_serves_beside_the_endpoint(hub: Hub) -> None:
    with _client(hub) as client:
        assert client.get("/health").json()["ok"] is True
        assert client.get("/attention").status_code == 200


async def _first_answer(app: FastAPI, method: str, params: dict[str, Any]) -> tuple[str, bytes]:
    """The content type and first body chunk of the answer to one modern request.

    Asked of the app directly, and given up on after that chunk: a test client
    waits for the whole body, which a stream that opens never ends.
    """
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    modern = {"mcp-protocol-version": "2026-07-28", "mcp-method": method, "host": "127.0.0.1:8600"}
    headers = [(k.encode(), v.encode()) for k, v in {**HEADERS, **modern}.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8600),
    }
    answered: asyncio.Future[tuple[str, bytes]] = asyncio.get_running_loop().create_future()
    kind = ""
    unread = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        if unread:
            return unread.pop()
        return await asyncio.Future()  # the client stays connected

    async def send(message: Any) -> None:
        nonlocal kind
        if message["type"] == "http.response.start":
            kind = dict(message["headers"])[b"content-type"].decode()
        elif not answered.done():
            answered.set_result((kind, message.get("body", b"")))

    async with app.router.lifespan_context(app):
        request = asyncio.create_task(app(scope, receive, send))
        try:
            return await asyncio.wait_for(answered, timeout=5)
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)


def test_a_listen_stream_is_refused_so_no_request_outlives_its_answer(hub: Hub) -> None:
    """An open `subscriptions/listen` stream is a request with no end, and the web
    server waits for open requests before it stops. The hub never notifies."""
    # Its own store: the app's shutdown stops the one it was built with.
    app = create_app(hub.config, RepoStore, lambda config: hub.lithos)
    listen = {
        "notifications": {},
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {},
        },
    }

    kind, body = asyncio.run(_first_answer(app, "subscriptions/listen", listen))

    assert kind.startswith("application/json"), kind  # one answer, not an event stream
    assert json.loads(body)["error"]["message"] == "Method not found"


def test_serve_builds_the_app_for_the_address_given_on_the_command_line(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    served: dict[str, Any] = {}
    monkeypatch.setattr("guardrail_hub.web.load_config", lambda path: hub.config)
    monkeypatch.setattr("guardrail_hub.web.RepoStore", lambda config: hub.store)
    monkeypatch.setattr("guardrail_hub.web.McpLithosTasks", lambda config: hub.lithos)
    monkeypatch.setattr("uvicorn.run", lambda app, **options: served.update(app=app, **options))

    assert serve(host="0.0.0.0", port=8700) == 0

    assert (served["host"], served["port"]) == ("0.0.0.0", 8700)
    # A request that never ends must not hold a stop until the service is killed.
    assert served["timeout_graceful_shutdown"] == STOP_GRACE_S
    # Reached by a network name, on the overridden port: not refused as a foreign host.
    with TestClient(served["app"], base_url="http://hub.test:8700") as client:
        assert _rpc(client, "tools/list").status_code == 200


def test_links_name_this_machine_when_the_hub_listens_on_every_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("guardrail_hub.web_mcp.socket.gethostname", lambda: "samsara")

    assert hub_url(ServerConfig(host="0.0.0.0", port=8600)) == "http://samsara:8600/"
    assert hub_url(ServerConfig(host="127.0.0.1", port=8601)) == "http://127.0.0.1:8601/"
    assert hub_url(ServerConfig(host="::1", port=8600)) == "http://[::1]:8600/"


# ── Decisions, read from Lithos ────────────────────────────────────────


def _task(task_id: str, resolved_at: str, outcome: str | None = "decision: accept") -> dict:
    return {
        "id": task_id,
        "title": f"task {task_id}",
        "outcome": outcome,
        "resolved_at": resolved_at,
        "metadata": {FINDING_KEY: SPRAWL_COMPLEXITY},
    }


def test_the_newest_completed_task_is_the_finding_s_decision() -> None:
    payload = {
        "tasks": [
            _task("old", "2026-11-01T00:00:00Z", "decision: leave"),
            _task("new", "2026-12-01T00:00:00Z", "decision: refactor"),
            "not a task",
            {"id": "x", "metadata": "not a dict"},
            {"id": 7, "metadata": {FINDING_KEY: "other|m|t"}},
        ]
    }

    assert finding_decisions(payload) == {
        SPRAWL_COMPLEXITY: Decision(
            "new",
            "task new",
            "decision: refactor",
            "2026-12-01T00:00:00Z",
            about=SPRAWL_COMPLEXITY,
            verdict="refactor",
        )
    }
    assert finding_decisions({"tasks": "nope"}) == {}


def test_a_decision_without_an_outcome_is_kept_and_a_long_one_is_cut() -> None:
    silent = finding_decisions({"tasks": [_task("a", "2026-12-01T00:00:00Z", None)]})
    wordy = finding_decisions({"tasks": [_task("b", "2026-12-01T00:00:00Z", "x" * 5000)]})

    assert silent[SPRAWL_COMPLEXITY].outcome == ""
    assert len(wordy[SPRAWL_COMPLEXITY].outcome) == 1000


async def test_decisions_ask_lithos_for_completed_finding_tasks() -> None:
    stub = LithosStub(answers={"lithos_task_list": [{"tasks": [_task("t-1", "2026-12-01")]}]})
    lithos = McpLithosTasks(LithosConfig(enabled=True), http_client=stub.http_client)

    decided = await lithos.decisions()

    assert decided[SPRAWL_COMPLEXITY].id == "t-1"
    assert stub.calls == [("lithos_task_list", {"status": "completed", "tags": [FINDING_TAG]})]
