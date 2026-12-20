"""The Attention page and its Lithos task action, over a hub-measured fixture repo.

Lithos is always a fake here: no test talks to a real Lithos.
"""

from __future__ import annotations

import dataclasses
import datetime
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from tests.conftest import commit_files, git, make_measurable_repo

from guardrail_hub.config import HubConfig, LithosConfig, MeasureConfig, ServerConfig
from guardrail_hub.errors import LithosError
from guardrail_hub.findings import ExceptionReview, ExceptionState, Finding
from guardrail_hub.lithos_tasks import TaskDraft, TaskRef, task_arguments, tool_payload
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
    fail: bool = False

    async def open_tasks(self) -> dict[str, TaskRef]:
        if self.fail:
            raise LithosError("Lithos at http://lithos is unavailable")
        return dict(self.existing)

    async def create(self, draft: TaskDraft) -> TaskRef:
        self.created.append(draft)
        ref = TaskRef(id="0123456789abcdef", title=draft.title)
        self.existing[draft.finding_key] = ref
        return ref


@dataclass(frozen=True)
class Hub:
    client: TestClient
    lithos: FakeLithos
    route_sha: str


def _hub(tmp_path: Path, *, project: str = "mini-project", lithos: bool = True) -> Hub:
    repo, _ = make_measurable_repo(tmp_path)
    commit_files(repo, {"src/mini/core.py": BRANCHY}, "add a router")
    config = HubConfig(
        repos=(RepoEntry(name="mini", path=repo, family="test", lithos_project=project),),
        server=ServerConfig(),
        measure=MeasureConfig(enabled=True, dir=tmp_path / "cache"),
        lithos=LithosConfig(enabled=lithos),
    )
    store = RepoStore(config)
    store.backfill()
    fake = FakeLithos()
    app = create_app(config, lambda config: store, lambda config: fake)
    return Hub(TestClient(app), fake, git(repo, "rev-parse", "HEAD").strip())


@pytest.fixture()
def hub(tmp_path: Path) -> Hub:
    return _hub(tmp_path)


ORIGIN = {"origin": "http://testserver"}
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
    assert made.headers["location"] == "/attention?repo=mini&created=0123456789abcdef"
    [draft] = hub.lithos.created
    assert (draft.title, draft.description, draft.project) == (
        "Split the router",
        "Why it matters",
        "mini-project",
    )
    assert draft.finding_key == KEY
    page = hub.client.get("/attention?created=0123456789abcdef").text
    assert "Created Lithos task" in page and "task <code>01234567</code>" in page


def test_an_existing_task_is_linked_not_duplicated(hub: Hub) -> None:
    hub.lithos.existing[KEY] = TaskRef(id="feedfacecafe0000", title="Already filed")

    form = hub.client.get("/attention/task", params=FORM).text
    made = hub.client.post("/attention/task", data=FORM, headers=ORIGIN, follow_redirects=False)

    assert "already covers this finding" in form
    assert made.headers["location"].endswith("created=feedfacecafe0000")
    assert hub.lithos.created == []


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
    assert sparkline((None, 5, 10)) == "0.0,19.0 48.0,10.0 96.0,1.0"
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
