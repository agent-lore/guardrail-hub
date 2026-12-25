"""The Attention page and its Lithos task action, over a hub-measured fixture repo.

Lithos is always a fake here: no test talks to a real Lithos.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.conftest import (
    LithosStub,
    commit_files,
    git,
    make_measurable_repo,
    mini_architecture,
)

from guardrail_hub import measure, web_attention
from guardrail_hub.config import HubConfig, LithosConfig, MeasureConfig, ServerConfig
from guardrail_hub.errors import LithosError, LithosRefusal
from guardrail_hub.findings import ExceptionReview, ExceptionState, Finding
from guardrail_hub.lithos_tasks import (
    Decision,
    LithosTasks,
    McpLithosTasks,
    TaskDraft,
    TaskRef,
    finding_decisions,
    finding_tasks,
    task_arguments,
    tool_payload,
)
from guardrail_hub.models import RepoEntry
from guardrail_hub.store import RepoStore
from guardrail_hub.web import create_app
from guardrail_hub.web_attention import draft, sparkline, window

# Eleven branches: complexity 12, one over the review threshold of 10.
BRANCHY = (
    "def route(x: int) -> int:\n"
    + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(11))
    + "    return -1\n"
)

KEY = "mini|function_complexity|mini.core.route"


@dataclass
class FakeLithos:
    """Records what the hub asks Lithos for."""

    created: list[TaskDraft] = field(default_factory=list)
    existing: dict[str, TaskRef] = field(default_factory=dict)
    decided: dict[str, Decision] = field(default_factory=dict)
    fail: bool = False
    fail_decisions: bool = False
    fail_create: bool = False
    refuse_create: str = ""  # a Lithos error code create answers with
    create_delay: float = 0.0

    async def open_tasks(self) -> dict[str, TaskRef]:
        if self.fail:
            raise LithosError("Lithos at http://lithos is unavailable")
        return dict(self.existing)

    async def decisions(self) -> dict[str, Decision]:
        if self.fail_decisions:
            raise LithosError("Lithos at http://lithos timed out listing completed tasks")
        return dict(self.decided)

    async def decision_log(self) -> list[tuple[str, Decision]]:
        if self.fail_decisions:
            raise LithosError("Lithos at http://lithos timed out listing completed tasks")
        return list(self.decided.items())

    async def create(self, draft: TaskDraft) -> TaskRef:
        if self.fail_create:
            raise LithosError("Lithos at http://lithos is unavailable")
        if self.refuse_create:
            raise LithosRefusal(f"refused with {self.refuse_create}", self.refuse_create)
        await asyncio.sleep(self.create_delay)  # a slow MCP call
        self.created.append(draft)
        ref = TaskRef(id="0123456789abcdef", title=draft.title)
        self.existing[draft.finding_key] = ref
        return ref


@dataclass(frozen=True)
class Hub:
    client: TestClient
    lithos: FakeLithos
    route_sha: str
    repo: Path


def _hub(
    tmp_path: Path,
    *,
    project: str = "mini-project",
    lithos: bool = True,
    policy: str = "",
    measure: bool = True,
    lithos_client: LithosTasks | None = None,
    grace_days: int = LithosConfig.refactor_grace_days,
    source: str = BRANCHY,
) -> Hub:
    repo, _ = make_measurable_repo(tmp_path)
    files = {"src/mini/core.py": source}
    if policy:
        files["docs/architecture.toml"] = mini_architecture(with_store=True) + policy
    commit_files(repo, files, "add a router")
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test", lithos_project=project),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
        lithos=LithosConfig(enabled=lithos, refactor_grace_days=grace_days),
    )
    store = RepoStore(config)
    if measure:
        store.measuring.backfill()
    fake = FakeLithos()
    app = create_app(config, lambda config: store, lambda config: lithos_client or fake)
    client = TestClient(app, base_url="http://127.0.0.1:8600")  # the hub's bind address
    return Hub(client, fake, git(repo, "rev-parse", "HEAD").strip(), repo)


@pytest.fixture()
def hub(tmp_path: Path) -> Hub:
    return _hub(tmp_path)


ORIGIN = {"origin": "http://127.0.0.1:8600"}
FORM = {"repo": "mini", "metric": "function_complexity", "target": "mini.core.route"}


def test_page_ranks_the_new_finding_with_its_commit_and_a_task_action(hub: Hub) -> None:
    page = hub.client.get("/attention")

    assert page.status_code == 200
    assert "New or worse in the last 30 days" in page.text
    assert "<code>mini.core.route</code>" in page.text
    assert hub.route_sha[:7] in page.text  # the commit that introduced it
    assert "/attention/task?repo=mini&amp;metric=function_complexity" in page.text
    for days in (7, 30, 90, 180):
        assert f">{days} days<" in page.text
    # A hotspot's fix commits, marked where the repo's subjects rarely name a kind.
    hotspots = page.text[page.text.index("Hotspots across the fleet") :].split("</section>")[0]
    assert "<code>mini.core</code>" in hotspots and "Fix commits" in hotspots
    assert "commits read in this repo name their kind" in hotspots and ">partial<" in hotspots


def test_json_carries_the_same_board(hub: Hub) -> None:
    data = hub.client.get("/attention.json?days=180").json()

    assert data["days"] == 180
    [finding] = [f for f in data["new_or_worse"] if f["target"] == "mini.core.route"]
    assert finding["status"] == "new" and finding["value"] == 12 and finding["threshold"] == 10
    assert finding["since_sha"] == hub.route_sha


def test_unsupported_window_falls_back_to_the_default(hub: Hub) -> None:
    assert hub.client.get("/attention.json?days=45").json()["days"] == 30
    assert window(90) == 90


def test_unknown_repo_filter_is_404(hub: Hub) -> None:
    assert hub.client.get("/attention?repo=nope").status_code == 404


def test_form_prefills_a_draft_that_creates_one_task(hub: Hub) -> None:
    form = hub.client.get("/attention/task", params=FORM)
    assert form.status_code == 200
    assert "mini: Review the new function complexity of mini.core.route" in form.text

    made = hub.client.post(
        "/attention/task",
        data={**FORM, "title": "Split the router", "description": "Why it matters"},
        headers=ORIGIN,
        follow_redirects=False,
    )

    assert made.status_code == 303
    assert made.headers["location"] == "/attention?repo=mini&days=30&created=0123456789abcdef"
    [draft] = hub.lithos.created
    assert (draft.title, draft.description, draft.project) == (
        "Split the router",
        "Why it matters",
        "mini-project",
    )
    assert draft.finding_key == KEY
    # What the finding measures now is recorded: a decision is compared with it later.
    assert isinstance(draft.metadata["guardrail_values"][KEY], int)
    page = hub.client.get("/attention?created=0123456789abcdef").text
    assert "Created Lithos task" in page and "task <code>01234567</code>" in page


def test_an_existing_task_is_linked_not_duplicated(hub: Hub) -> None:
    hub.lithos.existing[KEY] = TaskRef(id="feedfacecafe0000", title="Already filed")

    form = hub.client.get("/attention/task", params=FORM).text
    made = hub.client.post("/attention/task", data=FORM, headers=ORIGIN, follow_redirects=False)

    assert "already covers this finding" in form
    assert made.headers["location"].endswith("created=feedfacecafe0000")
    assert hub.lithos.created == []


def test_a_standing_decision_shows_instead_of_the_task_action(hub: Hub) -> None:
    decision = Decision(
        id="deadbeefcafe0000",
        title="Leave route",
        outcome="decision: leave - one dispatch table",
        resolved_at="2999-01-01T00:00:00Z",
    )

    before = hub.client.get("/attention").text.count("Create task")
    hub.lithos.decided[KEY] = decision
    page = hub.client.get("/attention")

    assert "decided <code>deadbeef</code>" in page.text
    assert "decision: leave - one dispatch table" in page.text
    assert 0 < page.text.count("Create task") < before  # other findings keep their action


def test_a_decision_made_before_the_code_last_grew_does_not_hide_the_task_action(
    hub: Hub,
) -> None:
    hub.lithos.decided[KEY] = Decision(
        id="deadbeefcafe0000", title="Leave route", outcome="x", resolved_at="2020-01-01T00:00:00Z"
    )

    page = hub.client.get("/attention")

    assert "decided <code>" not in page.text
    assert "Create task" in page.text


def test_an_accepted_finding_s_decision_shows_in_every_window(tmp_path: Path) -> None:
    accepted = (
        '\n[[exceptions]]\nmetric = "function_complexity"\ntarget = "mini.core.route"\n'
        + 'limit = 12\nreason = "one flat dispatch table"\nreview = "PR #1"\n'
    )
    hub = _hub(tmp_path, policy=accepted)  # near its limit: listed under exceptions
    hub.lithos.decided[KEY] = Decision(
        id="deadbeefcafe0000", title="Keep", outcome="x", resolved_at="2999-01-01T00:00:00Z"
    )

    week = hub.client.get("/attention", params={"days": 7}).text
    month = hub.client.get("/attention", params={"days": 30}).text

    assert "decided <code>deadbeef</code>" in week
    assert "decided <code>deadbeef</code>" in month


def test_decisions_that_cannot_be_read_are_said_so_not_shown_as_none(hub: Hub) -> None:
    hub.lithos.fail_decisions = True

    page = hub.client.get("/attention")

    assert page.status_code == 200
    assert "Recorded decisions could not be read from Lithos" in page.text
    assert "timed out listing completed tasks" in page.text
    assert "Create task" in page.text  # the findings and their actions still show


def test_cross_origin_post_is_refused(hub: Hub) -> None:
    refused = hub.client.post(
        "/attention/task", data=FORM, headers={"origin": "http://evil.example"}
    )
    missing = hub.client.post("/attention/task", data=FORM)

    assert refused.status_code == missing.status_code == 403
    assert hub.lithos.created == []


def test_a_finding_not_at_the_tip_is_404(hub: Hub) -> None:
    gone = {**FORM, "target": "mini.core.nothing"}

    assert hub.client.get("/attention/task", params=gone).status_code == 404
    assert hub.client.post("/attention/task", data=gone, headers=ORIGIN).status_code == 404


def test_lithos_down_is_a_badge_and_a_502_never_a_500(hub: Hub) -> None:
    hub.lithos.fail = True

    page = hub.client.get("/attention")
    made = hub.client.post("/attention/task", data=FORM, headers=ORIGIN)

    assert page.status_code == 200 and "Lithos is unavailable" in page.text
    assert "Create task" not in page.text
    assert made.status_code == 502


def test_no_task_action_without_lithos_or_a_project(tmp_path: Path) -> None:
    off = _hub(tmp_path / "off", lithos=False)
    unmapped = _hub(tmp_path / "unmapped", project="")

    for hub in (off, unmapped):
        assert "Create task" not in hub.client.get("/attention").text
        assert hub.client.get("/attention/task", params=FORM).status_code == 404


def test_sparkline_scales_to_the_box() -> None:
    assert sparkline((None, 5, 10)) == "0.0,19.0 48.0,19.0 96.0,1.0"  # 5..10 fills the box
    assert sparkline((719, 729)) == "0.0,19.0 96.0,1.0"  # a small rise still shows
    assert sparkline((12, 12)) == "0.0,10.0 96.0,10.0"
    assert sparkline(()) == "0.0,19.0 96.0,19.0"


def test_task_arguments_carry_both_project_conventions_and_the_finding_key() -> None:
    draft = TaskDraft(
        title="t", description="d", project="robot-companion", finding_key=KEY, metadata={"a": 1}
    )

    args = task_arguments(draft, "guardrail-hub")

    assert args["agent"] == "guardrail-hub"
    assert args["tags"] == ["project:robot-companion", "guardrail-finding", "guardrails"]
    assert args["metadata"] == {"a": 1, "project": "robot-companion", "guardrail_finding": KEY}


def test_payload_decoding_reads_structured_text_and_error_envelopes() -> None:
    assert tool_payload(SimpleNamespace(structured_content={"tasks": []})) == {"tasks": []}
    text = SimpleNamespace(structured_content=None, content=[SimpleNamespace(text='{"a": 1}')])
    assert tool_payload(text) == {"a": 1}
    for bad in (
        SimpleNamespace(is_error=True),
        SimpleNamespace(structured_content={"status": "error", "message": "nope"}),
        SimpleNamespace(structured_content=None, content=[SimpleNamespace(text="not json")]),
        SimpleNamespace(structured_content=None, content=[]),
    ):
        with pytest.raises(LithosError):
            tool_payload(bad)


def test_titles_name_the_decision_a_task_asks_for() -> None:
    def review(state: ExceptionState) -> ExceptionReview:
        return ExceptionReview("r", "function_length", "pkg.parse", 360, 368, state, "f.toml", "")

    finding = Finding(
        repo="r", metric="function_length", target="pkg.parse", path="", module="pkg",
        value=368, threshold=75, policy="review", status="new", before=None, since_sha="a" * 40,
        since_date=datetime.date(2026, 12, 1), accepted=False, exception_limit=360, trend=(368,),
        churn=0.0, score=1.0,
    )  # fmt: skip
    edge = dataclasses.replace(finding, metric="component_edge", target="Web -> Store")
    entry = RepoEntry(name="r", path=Path("/r"), lithos_project="r")

    def title(f: Finding | None, r: ExceptionReview | None) -> str:
        return draft(entry, f, r, "http://hub/").title

    assert title(finding, review("lapsed")) == (
        "r: Decide whether to refactor pkg.parse or change its function length limit"
    )
    assert title(None, review("retired")).startswith("r: Remove the function length exception")
    assert title(finding, None) == "r: Review the new function length of pkg.parse"
    assert title(edge, None) == "r: Review the new dependency Web -> Store"
    assert "http://hub/repos/r" in draft(entry, finding, None, "http://hub/").description


def test_dns_rebinding_is_refused_even_with_a_matching_origin(hub: Hub) -> None:
    rebound = hub.client.post(
        "/attention/task",
        data=FORM,
        headers={"host": "evil.example", "origin": "http://evil.example"},
    )

    assert rebound.status_code == 403
    assert hub.lithos.created == []


def test_form_body_is_bounded_and_must_be_urlencoded(hub: Hub) -> None:
    as_json = hub.client.post("/attention/task", json=FORM, headers=ORIGIN)
    huge = hub.client.post(
        "/attention/task", data={**FORM, "description": "x" * 70_000}, headers=ORIGIN
    )

    assert as_json.status_code == 415
    assert huge.status_code == 413
    assert hub.lithos.created == []


def test_a_failed_create_keeps_the_operators_edits_on_the_form(hub: Hub) -> None:
    hub.lithos.fail_create = True

    page = hub.client.post(
        "/attention/task",
        data={**FORM, "title": "Split the router", "description": "Kept"},
        headers=ORIGIN,
    )

    assert page.status_code == 502
    assert "Lithos is unavailable: Lithos at http://lithos is unavailable" in page.text
    assert 'value="Split the router"' in page.text and ">Kept</textarea>" in page.text
    assert '<button type="submit" disabled>' in page.text


def test_a_refused_create_shows_lithos_reason_and_can_be_retried(hub: Hub) -> None:
    hub.lithos.refuse_create = "agent_not_registered"

    page = hub.client.post("/attention/task", data=FORM, headers=ORIGIN)

    assert page.status_code == 502
    assert "Lithos refused the task: refused with agent_not_registered" in page.text
    assert '<button type="submit">Create Lithos task</button>' in page.text


def test_a_refusal_through_the_mcp_sdk_reaches_the_form_with_a_retry(tmp_path: Path) -> None:
    refused = {
        "status": "error",
        "code": "agent_not_registered",
        "message": "Agent id 'guardrail-hub' is not registered.",
        "similar_ids": [],
    }
    stub = LithosStub(answers={"lithos_agent_register": [refused]})
    config = LithosConfig(enabled=True, url="http://lithos.test/mcp")
    hub = _hub(tmp_path, lithos_client=McpLithosTasks(config, http_client=stub.http_client))

    page = hub.client.post("/attention/task", data=FORM, headers=ORIGIN)

    assert page.status_code == 502
    assert (
        "Lithos refused the task: Agent id &#39;guardrail-hub&#39; is not registered. "
        + "The hub&#39;s id is [lithos] agent in its config."
    ) in page.text
    assert "Lithos is unavailable" not in page.text
    assert '<button type="submit">Create Lithos task</button>' in page.text


def test_malformed_task_lists_from_lithos_are_skipped_not_fatal() -> None:
    payload = {
        "tasks": [
            "not a task",
            {"id": "a1", "metadata": "not a dict"},
            {"id": 7, "metadata": {"guardrail_finding": KEY}},
            {"id": "b2", "title": "ok", "metadata": {"guardrail_finding": KEY}},
        ]
    }

    assert finding_tasks(payload) == {KEY: TaskRef(id="b2", title="ok")}
    assert finding_tasks({"tasks": "nope"}) == {}


def test_the_value_a_task_recorded_is_read_only_when_it_is_a_number() -> None:
    def decided(values: object) -> int | None:
        metadata = {"guardrail_finding": KEY, "guardrail_values": values}
        task = {"id": "t-1", "resolved_at": "2026-12-01T00:00:00Z", "metadata": metadata}
        return finding_decisions({"tasks": [task]})[KEY].value

    assert decided({KEY: 14}) == 14
    assert decided({KEY: "14"}) is None
    assert decided({KEY: True}) is None
    assert decided({"another|key|x": 14}) is None
    assert decided([14]) is None
    assert decided(None) is None


def test_a_decision_carries_the_verdict_its_outcome_opens_with_and_when_it_was_filed() -> None:
    def decided(outcome: object) -> Decision:
        metadata = {"guardrail_finding": KEY}
        task = {"id": "t-1", "resolved_at": "2026-12-02T00:00:00Z", "metadata": metadata}
        task |= {"outcome": outcome, "created_at": "2026-12-01T00:00:00Z"}
        return finding_decisions({"tasks": [task]})[KEY]

    assert decided("decision: refactor\nwhy: two jobs").verdict == "refactor"
    assert decided("\n**Decision:** Leave - one table").verdict == "leave"
    assert decided("- decision: `accept`").verdict == "accept"
    assert decided("decision: policy").created_at == "2026-12-01T00:00:00Z"
    # Free text decides nothing: not another word, not the format quoted further down.
    assert decided("decision: refactored already").verdict == ""
    assert decided("decision: refactor was rejected").verdict == ""
    assert decided("decision: refactor-not-needed").verdict == ""
    assert decided("decision: refactor_later").verdict == ""
    assert decided("decision: leave - one dispatch table").verdict == "leave"
    assert decided("decision: refactor (pull request 12)").verdict == "refactor"
    # The format copied with nothing picked is not a decision to refactor.
    assert decided("decision: refactor | accept | policy | leave").verdict == ""
    assert decided("decision: `refactor`/`accept`").verdict == ""
    assert decided("decision: refactor / extract the parser").verdict == "refactor"
    assert decided("decision: " + "*" * 300_000).verdict == ""
    assert decided("Split it.\ndecision: refactor").verdict == ""
    assert decided("we took the decision: refactor").verdict == ""
    assert decided(None).verdict == "" and decided(7).verdict == ""


def test_attention_ranks_a_finding_by_the_churn_up_to_the_commit_it_describes(hub: Hub) -> None:
    def churn_shown() -> list[str]:
        return re.findall(r"churn (\d+)", hub.client.get("/attention").text)

    before = churn_shown()
    core = hub.repo / "src/mini/core.py"
    more = "".join(f"ROW_{n} = {n}\n" for n in range(300))
    commit_files(hub.repo, {"src/mini/core.py": core.read_text(encoding="utf-8") + more})

    # The new commit is not measured: the findings, and what ranks them, are
    # still the measured commit's. Only the fleet's hotspots follow the branch.
    assert before and churn_shown() == before


def test_a_refactor_that_never_landed_gets_its_task_action_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fixture's commits are dated, so that a task can be older than the grace period.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00+00:00")
    hub = _hub(tmp_path)
    decision = Decision(
        id="deadbeefcafe0000",
        title="Split route",
        outcome="x",
        resolved_at="2026-02-02T00:00:00Z",
        verdict="leave",
        created_at="2026-02-01T00:00:00Z",
    )

    hub.lithos.decided[KEY] = decision
    left = hub.client.get("/attention").text
    hub.lithos.decided[KEY] = dataclasses.replace(decision, verdict="refactor")
    never_landed = hub.client.get("/attention").text

    assert "decided <code>deadbeef</code>" in left
    assert "decided <code>" not in never_landed
    assert never_landed.count("Create task") == left.count("Create task") + 1


def test_the_configured_grace_period_is_the_one_the_page_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00+00:00")
    hub = _hub(tmp_path, grace_days=3650)
    hub.lithos.decided[KEY] = Decision(
        id="deadbeefcafe0000",
        title="Split route",
        outcome="x",
        resolved_at="2026-02-02T00:00:00Z",
        verdict="refactor",
        created_at="2026-02-01T00:00:00Z",
    )

    assert "decided <code>deadbeef</code>" in hub.client.get("/attention").text


# ── Regressions from the review of #10 ────────────────────────────────


def test_an_unmeasured_newest_commit_turns_task_actions_off(hub: Hub) -> None:
    commit_files(hub.repo, {"src/mini/core.py": "def route(x: int) -> int:\n    return x\n"}, "fix")

    page = hub.client.get("/attention")
    form = hub.client.get("/attention/task", params=FORM)
    made = hub.client.post("/attention/task", data=FORM, headers=ORIGIN)

    assert page.status_code == 200
    assert "Newest commit not measured yet in mini" in page.text
    assert "Create task" not in page.text
    assert form.status_code == made.status_code == 409
    assert "is not measured yet" in form.text
    assert hub.lithos.created == []


def test_a_repo_with_no_measurements_is_409_not_500(tmp_path: Path) -> None:
    hub = _hub(tmp_path, measure=False)

    assert hub.client.get("/attention/task", params=FORM).status_code == 409
    assert hub.client.post("/attention/task", data=FORM, headers=ORIGIN).status_code == 409


def test_the_selected_window_follows_the_task_through_form_post_and_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = (datetime.date.today() - datetime.timedelta(days=45)).isoformat() + "T12:00:00"
    monkeypatch.setenv("GIT_AUTHOR_DATE", old)
    monkeypatch.setenv("GIT_COMMITTER_DATE", old)
    repo, _ = make_measurable_repo(tmp_path)  # the Api -> Store dependency is 45 days old
    monkeypatch.delenv("GIT_AUTHOR_DATE")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    commit_files(repo, {"src/mini/core.py": BRANCHY}, "add a router")
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test", lithos_project="mini-project"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
        lithos=LithosConfig(enabled=True),
    )
    store = RepoStore(config)
    store.measuring.backfill()
    fake = FakeLithos()
    client = TestClient(
        create_app(config, lambda config: store, lambda config: fake),
        base_url="http://127.0.0.1:8600",
    )
    edge = {"repo": "mini", "metric": "component_edge", "target": "Api -> Store"}

    board = client.get("/attention?days=90").text
    assert "days=90" in board and "target=Api+-%3E+Store" in board
    assert client.get("/attention/task", params={**edge, "days": 30}).status_code == 404
    form = client.get("/attention/task", params={**edge, "days": 90})
    assert form.status_code == 200 and 'name="days" value="90"' in form.text
    made = client.post(
        "/attention/task", data={**edge, "days": "90"}, headers=ORIGIN, follow_redirects=False
    )
    assert made.headers["location"] == "/attention?repo=mini&days=90&created=0123456789abcdef"
    assert "accept it with one file" in fake.created[0].description
    assert "has no limit" in fake.created[0].description  # a dependency exception


async def test_overlapping_submits_create_one_task(hub: Hub) -> None:
    hub.lithos.create_delay = 0.2
    transport = httpx.ASGITransport(app=hub.client.app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8600") as http:
        first, second = await asyncio.gather(
            http.post("/attention/task", data=FORM, headers=ORIGIN),
            http.post("/attention/task", data=FORM, headers=ORIGIN),
        )

    assert first.status_code == second.status_code == 303
    assert first.headers["location"] == second.headers["location"]
    assert len(hub.lithos.created) == 1


def test_a_malformed_policy_is_reported_for_its_repo_not_a_500(tmp_path: Path) -> None:
    hub = _hub(tmp_path, policy='\n[review]\nfunction_length = "75"\n')

    page = hub.client.get("/attention")
    data = hub.client.get("/attention.json")

    assert page.status_code == data.status_code == 200
    assert "its policy cannot be applied" in page.text
    assert [name for name, _ in data.json()["errors"]] == ["mini"]
    assert hub.client.get("/attention/task", params=FORM).status_code == 409


def test_questions_only_offer_exceptions_the_kit_accepts() -> None:
    entry = RepoEntry(name="r", path=Path("/r"), lithos_project="r")
    finding = Finding(
        repo="r", metric="function_complexity", target="pkg.run", path="", module="pkg",
        value=14, threshold=10, policy="invariant", status="new", before=None,
        since_sha="a" * 40, since_date=datetime.date(2026, 12, 1), accepted=False,
        exception_limit=None, trend=(14,), churn=0.0, score=1.0,
    )  # fmt: skip
    retired = ExceptionReview(
        "r", "function_length", "pkg.gone", 90, None, "retired", "gone.toml", ""
    )

    invariant = draft(entry, finding, None, "http://hub/").description
    removal = draft(entry, None, retired, "http://hub/").description

    assert "no exception can accept" in invariant and "architecture-exceptions" not in invariant
    assert "remove `gone.toml`" in removal


def _finding(**changes: object) -> Finding:
    base = Finding(
        repo="r", metric="function_complexity", target="pkg.run", path="", module="pkg",
        value=14, threshold=10, policy="review", status="new", before=None,
        since_sha="a" * 40, since_date=datetime.date(2026, 12, 1), accepted=False,
        exception_limit=None, trend=(14,), churn=0.0, score=1.0,
    )  # fmt: skip
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


ENTRY = RepoEntry(name="r", path=Path("/r"), lithos_project="r")


def test_the_filed_task_links_back_to_its_window() -> None:
    text = draft(ENTRY, _finding(), None, "http://hub/", 90).description

    assert "http://hub/attention?repo=r&days=90" in text


def test_a_context_finding_is_informational_not_an_invariant() -> None:
    text = draft(ENTRY, _finding(policy="context"), None, "http://hub/").description

    assert "context finding" in text and "blocks nothing" in text
    assert "invariant" not in text and "architecture-exceptions" not in text


def test_a_ratchet_finding_asks_for_a_change_or_a_reason_never_for_an_exception() -> None:
    def text(metric: str, target: str, budget: int | None = 3) -> tuple[str, str]:
        finding = _finding(
            metric=metric, target=target, threshold=None, policy="invariant", budget=budget
        )
        made = draft(ENTRY, finding, None, "http://hub/")
        return made.title, made.description

    title, cycle = text("component_cycle", "Api + Core")
    assert title == "r: Break the component cycle Api + Core"
    assert "which dependency in this cycle should not exist" in cycle
    title, reach = text("private_reach", "pkg.store")
    assert title == "r: Decide the interface of pkg.store: other modules use its private names"
    assert "Never rename a name public only to move the count" in reach
    title, tests = text("tests_private_import", "pkg.store")
    assert title == "r: Test pkg.store through its interface: tests import its private names"
    for described, budget in (
        (cycle, "component_cycles"),
        (reach, "cross_module_private_refs"),
        (tests, "tests_private_imports"),
    ):
        assert f"`[budgets] {budget} = 3` holds the repo-wide count" in described
        assert "if the count is lower, lower the budget" in described
        assert "docs/architecture-exceptions" not in described
    # One import is a candidate: a group whose members all reach each other can hold two loops.
    assert "removing one import may leave a smaller cycle" in cycle
    assert "smaller cycle" not in reach
    # A repo that declares no budget for the count is not told to lower one.
    _, undeclared = text("private_reach", "pkg.store", budget=None)
    assert "declares no `[budgets] cross_module_private_refs`" in undeclared
    assert "holds the repo-wide count" not in undeclared and "lower the budget" not in undeclared


def test_an_accepted_dependency_asks_whether_the_decision_holds_not_for_a_second_exception() -> (
    None
):
    edge = _finding(metric="component_edge", target="Web -> Store", value=None, accepted=True)

    text = draft(ENTRY, edge, None, "http://hub/").description

    assert "already accepts this finding" in text and "never add a second" in text
    assert "accept it with one file" not in text


def test_an_accepted_finding_s_task_leaves_room_for_the_target_s_other_metric() -> None:
    complex_and_accepted = _finding(accepted=True, exception_limit=19)

    text = draft(ENTRY, complex_and_accepted, None, "http://hub/").description

    # The kit keys an exception by metric and target: its length needs a second file.
    assert "one exception per metric and target" in text
    assert "never add a second for this metric" in text
    assert "a file of its own" in text and "per target," not in text


def test_unused_headroom_asks_to_lower_the_limit() -> None:
    roomy = ExceptionReview(
        "r", "function_length", "pkg.run", 200, 90, "unused_headroom", "run.toml", ""
    )

    text = draft(
        ENTRY, _finding(accepted=True, exception_limit=200), roomy, "http://hub/"
    ).description

    assert "lower the limit in `run.toml` to 104 (today's value of 90 plus 15%)" in text


# ── The Decisions page ─────────────────────────────────────────────────


def test_the_decisions_page_counts_outcomes_per_metric_and_lists_what_did_not_hold(
    hub: Hub,
) -> None:
    route = "mini|function_complexity|mini.core.route"
    hub.lithos.decided = {
        route: Decision(
            "t-grew-0001", "Route", "decision: leave", "2000-01-01T00:00:00Z", verdict="leave"
        ),
        "mini|function_length|mini.core.gone": Decision(
            "t-2", "Gone", "no verdict here", "2026-12-01T00:00:00Z"
        ),
    }

    page = hub.client.get("/decisions")
    other = hub.client.get("/decisions", params={"repo": "mini"})

    assert page.status_code == 200 and other.status_code == 200
    assert "2 findings decided by 2 tasks" in page.text
    assert '<code class="muted">function_complexity</code>' in page.text
    assert "unreadable" in page.text
    # The route appeared after that decision: it is listed as one that did not hold.
    assert "state-grew" in page.text and "t-grew-0" in page.text
    assert hub.client.get("/decisions", params={"repo": "nope"}).status_code == 404


def test_the_decisions_page_counts_every_decision_that_did_not_hold_and_lists_the_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = _hub(tmp_path, source=BRANCHY + "\n\n" + BRANCHY.replace("route", "relay"))
    hub.lithos.decided = {
        f"mini|function_complexity|mini.core.{name}": Decision(
            f"t-{name}", name, "decision: leave", f"2000-01-0{day}T00:00:00Z", verdict="leave"
        )
        for day, name in enumerate(("route", "relay"), start=1)
    }
    monkeypatch.setattr(web_attention, "NOT_HELD_SHOWN", 1)

    page = hub.client.get("/decisions").text

    assert 'Decisions that did not hold <span class="muted">(2)</span>' in page
    assert "Showing the newest 1 of 2." in page
    assert "t-relay" in page and "t-route" not in page


def test_the_decisions_page_shows_what_each_verdict_s_outcomes_say_of_the_alert(
    hub: Hub,
) -> None:
    hub.lithos.decided = {
        "mini|function_complexity|mini.core.route": Decision(
            "t-1",
            "Route",
            "decision: leave",
            "2999-01-01T00:00:00Z",
            verdict="leave",
            alert="unhelpful",
        ),
    }

    page = hub.client.get("/decisions").text

    assert "Was the alert worth raising" in page
    assert '<th class="num">unhelpful</th>' in page


def test_the_attention_page_says_when_a_repo_s_history_is_still_being_measured(
    tmp_path: Path,
) -> None:
    repo, (_, _, head) = make_measurable_repo(tmp_path)
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test"),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
    )
    measure.measure(config.measure.dir, config.repos[0], head)
    partly = TestClient(create_app(config), base_url="http://127.0.0.1:8600")

    page = partly.get("/attention").text
    RepoStore(config).measuring.backfill()
    settled = TestClient(create_app(config), base_url="http://127.0.0.1:8600").get("/attention")

    assert "mini: 2 mainline commits still to measure" in page
    assert "is listed as standing, and a dependency that did is not listed" in page
    assert "still to measure" not in settled.text


def test_the_decisions_page_says_so_when_nothing_is_decided(hub: Hub) -> None:
    page = hub.client.get("/decisions")

    assert page.status_code == 200
    assert "No completed finding task yet" in page.text


def test_the_decisions_page_renders_with_lithos_down_or_off(tmp_path: Path) -> None:
    down = _hub(tmp_path / "down")
    down.lithos.fail_decisions = True
    off = _hub(tmp_path / "off", lithos=False)

    failed, disabled = down.client.get("/decisions"), off.client.get("/decisions")

    assert failed.status_code == 200 and disabled.status_code == 200
    assert "Decisions could not be read from Lithos" in failed.text
    assert "no <code>[lithos]</code> table" in disabled.text
    assert "findings decided" not in failed.text + disabled.text
