"""The one Lithos seam: find and create tasks for guardrail findings.

This is the hub's only write to an outside service, so it stays narrow: list
the open tasks about findings (to show a link instead of a duplicate button),
list the completed ones (what was decided, so nobody decides it twice) and
create one task. Every call opens a short MCP session over streamable
HTTP with a deadline; any transport or protocol failure becomes a
``LithosError`` the views render as a badge, never a 500.

Each task carries both ``project:<slug>`` and ``metadata.project`` (Lithos
agents query by either), plus the finding's identity in
``metadata.guardrail_finding`` so the hub can recognise its own tasks.

Lithos refuses writes by an agent id nobody registered, so the hub registers
its configured id (idempotent) in the session of its first write, and again
if Lithos later reports it unknown (a fresh database).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from guardrail_hub.config import LithosConfig
from guardrail_hub.errors import LithosError, LithosRefusal

FINDING_TAG = "guardrail-finding"
FINDING_KEY = "guardrail_finding"
# Other findings the same task decides (a file's findings are one decision).
COVERS_KEY = "guardrail_covers"
MAX_COVERED = 50  # a cluster's findings; anything longer is not a hub draft
# What each finding the task decides measured when the task was drafted, by
# finding key (whoever completes the task after changing the code corrects it):
# what a later measurement is compared with once no history reaches back.
VALUES_KEY = "guardrail_values"
# How the hub appears in Lithos's agent registry.
AGENT_NAME = "Guardrail Hub"
AGENT_TYPE = "guardrail-hub"
MAX_OUTCOME = 1000  # a decision's outcome, as much of it as the hub passes on
# What a completed task can say was decided, on the first line of its outcome
# (`decision: refactor`): the form the guardrails skill asks for.
VERDICTS = ("refactor", "accept", "policy", "leave")
_VERDICT = re.compile(r"[\s*`_>#-]*decision[\s*`_]*:[\s*`_]*([a-z]+)(?![\w-])", re.IGNORECASE)
_EMPHASIS = " \t*`_"
# The format copied without picking one: another of the choices after a separator.
_CHOICE = re.compile(r"[|/][\s*`_]*(?:" + "|".join(VERDICTS) + r")(?![\w-])", re.IGNORECASE)
# Whether the alert was worth raising, on a line of its own in the outcome
# (`alert: useful`): the judgment the skill's pull-request template asks for.
ALERTS = ("useful", "justified", "unhelpful")
_ALERT = re.compile(
    r"[\s*`_>#-]*alert(?:\s+was)?[\s*`_]*:[\s*`_]*(" + "|".join(ALERTS) + r")(?![\w-])",
    re.IGNORECASE,
)
_ALERT_CHOICE = re.compile(r"[|/][\s*`_]*(?:" + "|".join(ALERTS) + r")(?![\w-])", re.IGNORECASE)
_AGENT_ID_CODES = frozenset({"agent_not_registered", "agent_id_case_mismatch", "invalid_agent_id"})


@dataclass(frozen=True)
class TaskRef:
    id: str
    title: str


@dataclass(frozen=True)
class TaskDraft:
    """A task as the operator confirmed it on the hub's form."""

    title: str
    description: str
    project: str
    finding_key: str
    tags: tuple[str, ...] = ("guardrails",)
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    """A completed task about a finding: what was decided, in the completer's words."""

    id: str
    title: str
    outcome: str
    resolved_at: str
    # What the task says the finding measured: at the draft, unless corrected
    # when the task was completed (None: not recorded).
    value: int | None = None
    # The finding the task was filed for: this one, or another in the same file.
    about: str = ""
    # What the outcome's first line says was decided: one of ``VERDICTS``, or
    # "" where it does not say so in the form the skill asks for.
    verdict: str = ""
    # When the task was filed (an ISO timestamp, "" where Lithos gave none).
    created_at: str = ""
    # Whether the alert was worth raising, in the completer's judgment: one of
    # ``ALERTS``, or "" where the outcome does not say.
    alert: str = ""


class LithosTasks(Protocol):
    """What the views need from Lithos (the tests supply a fake)."""

    async def open_tasks(self) -> dict[str, TaskRef]: ...

    async def decisions(self) -> dict[str, Decision]: ...

    async def decision_log(self) -> list[tuple[str, Decision]]: ...

    async def create(self, draft: TaskDraft) -> TaskRef: ...


def _decoded(result: Any) -> Any:
    """A tool result's value: its structured content, else its JSON text block."""
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    blocks = getattr(result, "content", []) or []
    text = str(getattr(blocks[0], "text", "") or "") if blocks else ""
    try:
        return json.loads(text) if text else None
    except json.JSONDecodeError as exc:
        raise LithosError("Lithos returned a non-JSON result") from exc


def tool_payload(result: Any) -> dict[str, Any]:
    """A tool result as a dict, or a LithosError for any refusal or oddity.

    Lithos reports its own refusals (unknown task, invalid input) as an
    ordinary result carrying ``status: "error"``, not as a protocol error.
    """
    if getattr(result, "is_error", False):
        raise LithosError("Lithos refused the call")
    value = _decoded(result)
    if not isinstance(value, dict):
        raise LithosError("Lithos returned a non-object result")
    if value.get("status") == "error":
        raise refusal(value)
    return value


def refusal(envelope: Mapping[str, Any]) -> LithosRefusal:
    """Lithos's error envelope as an error; an agent-id refusal points at the hub config."""
    code = str(envelope.get("code") or "")
    message = str(envelope.get("message") or code or "error")
    if code in _AGENT_ID_CODES:
        use = envelope.get("existing_id") or envelope.get("suggested_id")
        hint = f" Lithos suggests {use!r}." if isinstance(use, str) and use else ""
        message += f" The hub's id is [lithos] agent in its config.{hint}"
    return LithosRefusal(message, code)


def _covered(metadata: Mapping[str, Any]) -> list[str]:
    """The other finding keys a task says it decides (untrusted: strings only, capped)."""
    listed = metadata.get(COVERS_KEY)
    keys = [key for key in listed if isinstance(key, str)] if isinstance(listed, list) else []
    return keys[:MAX_COVERED]


def _finding_tasks(payload: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each listed task by every finding it is about: the one it names and any
    it covers. Malformed entries (Lithos data is untrusted) are skipped."""
    tasks = payload.get("tasks")
    for task in tasks if isinstance(tasks, list) else []:
        metadata = task.get("metadata") if isinstance(task, dict) else None
        if not isinstance(metadata, dict):
            continue
        key = metadata.get(FINDING_KEY)
        if isinstance(key, str) and isinstance(task.get("id"), str) and task["id"]:
            # Each finding once, however often the task lists it.
            for about in dict.fromkeys([key, *_covered(metadata)]):
                yield about, task


def _baseline(task: Mapping[str, Any], key: str) -> int | None:
    """What the task says the finding measured (untrusted)."""
    values = task["metadata"].get(VALUES_KEY)
    value = values.get(key) if isinstance(values, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def verdict(outcome: str) -> str:
    """The decision an outcome opens with, or "" (the text is free and untrusted).

    Only the first line that has any text is read, so prose further down that
    quotes the format ("decision: refactor was considered") decides nothing.
    """
    first = next((line for line in outcome.splitlines() if line.strip()), "")
    found = _VERDICT.match(first)
    if found is None or found.group(1).lower() not in VERDICTS:
        return ""
    # The word stands alone or is followed by punctuation ("leave - one table").
    # More words after it ("refactor was rejected") are a sentence, and another
    # choice after it ("refactor | accept") is the format with nothing picked.
    rest = first[found.end() :].lstrip(_EMPHASIS)
    return "" if rest[:1].isalnum() or _CHOICE.match(rest) else found.group(1).lower()


def alert(outcome: str) -> str:
    """Whether the outcome says the alert was worth raising, or "" (free, untrusted text).

    The first line that opens with ``alert:`` (or "Alert was:", as the
    pull-request template words it) and names exactly one answer.
    """
    for line in outcome.splitlines():
        found = _ALERT.match(line)
        if found is not None:
            rest = line[found.end() :]
            picked = _ALERT_CHOICE.search(rest) is None
            return found.group(1).lower() if picked else ""
    return ""


def baselines(measured: Mapping[str, int | None]) -> dict[str, dict[str, int]]:
    """The metadata that records what each finding measures now (empty: nothing to record)."""
    values = {key: value for key, value in measured.items() if value is not None}
    return {VALUES_KEY: values} if values else {}


def finding_tasks(payload: Mapping[str, Any]) -> dict[str, TaskRef]:
    """Open tasks by finding key."""
    return {
        key: TaskRef(id=task["id"], title=str(task.get("title", "")))
        for key, task in _finding_tasks(payload)
    }


def decision_log(payload: Mapping[str, Any]) -> list[tuple[str, Decision]]:
    """Every completed task, once per finding key it is about."""
    return [
        (
            key,
            Decision(
                id=task["id"],
                title=str(task.get("title", "")),
                outcome=str(task.get("outcome") or "")[:MAX_OUTCOME],
                resolved_at=str(task.get("resolved_at") or ""),
                value=_baseline(task, key),
                about=str(task["metadata"].get(FINDING_KEY) or ""),
                verdict=verdict(str(task.get("outcome") or "")),
                created_at=str(task.get("created_at") or ""),
                alert=alert(str(task.get("outcome") or "")),
            ),
        )
        for key, task in _finding_tasks(payload)
    ]


def newest(log: Iterable[tuple[str, Decision]]) -> dict[str, Decision]:
    """The newest completed task per finding key. Of two completed at the same
    moment, the one filed later, so the answer does not depend on the order listed."""
    found: dict[str, Decision] = {}
    for key, decision in log:
        held = found.get(key)
        age = (decision.resolved_at, decision.created_at, decision.id)
        if held is None or age > (held.resolved_at, held.created_at, held.id):
            found[key] = decision
    return found


def finding_decisions(payload: Mapping[str, Any]) -> dict[str, Decision]:
    """The newest completed task per finding key."""
    return newest(decision_log(payload))


def task_arguments(draft: TaskDraft, agent: str) -> dict[str, Any]:
    """``lithos_task_create`` arguments: both project conventions, plus the finding key."""
    tags = [f"project:{draft.project}", FINDING_TAG, *draft.tags]
    metadata = {**draft.metadata, "project": draft.project, FINDING_KEY: draft.finding_key}
    return {
        "title": draft.title,
        "agent": agent,
        "description": draft.description,
        "tags": list(dict.fromkeys(tags)),
        "metadata": metadata,
    }


class ToolSession(Protocol):
    """The part of an MCP client session the hub uses."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


SessionFactory = Callable[[], AbstractAsyncContextManager[ToolSession]]


class McpLithosTasks:
    """``LithosTasks`` over the Lithos MCP endpoint.

    ``sessions`` replaces the whole MCP session and ``http_client`` only its
    HTTP client (an ``httpx2.AsyncClient`` factory, as the MCP SDK takes):
    the tests script Lithos with one or the other, never a live server.
    """

    def __init__(
        self,
        config: LithosConfig,
        sessions: SessionFactory | None = None,
        *,
        http_client: Callable[[], Any] | None = None,
    ) -> None:
        self._config = config
        self._sessions = sessions or self._mcp_session
        self._http_client = http_client
        # Registrations this client made (0: none yet), and one lock so that
        # overlapping first writes register once.
        self._registrations = 0
        self._register_lock = asyncio.Lock()

    @asynccontextmanager
    async def _mcp_session(self) -> AsyncIterator[ToolSession]:
        async with AsyncExitStack() as stack:
            http = (
                await stack.enter_async_context(self._http_client()) if self._http_client else None
            )
            read, write = await stack.enter_async_context(
                streamable_http_client(self._config.url, http_client=http)
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            yield session

    async def _call(self, tool: str, arguments: dict[str, Any], *, write: bool = False) -> dict:
        """One tool call in its own session.

        Lithos's answer, refusal included, is taken inside the session and
        raised only after it has closed: raised inside, the SDK's task groups
        would wrap it in exception groups and it would read as an outage.
        """
        try:
            async with asyncio.timeout(self._config.timeout_s), self._sessions() as session:
                answer = await self._answer(session, tool, arguments, write)
        except Exception as exc:  # transport, protocol and timeout failures alike
            raise LithosError(f"Lithos at {self._config.url} is unavailable") from exc
        if isinstance(answer, LithosError):
            raise answer
        return answer

    async def _answer(
        self, session: ToolSession, tool: str, arguments: dict[str, Any], write: bool
    ) -> dict | LithosError:
        try:
            if write:
                return await self._write(session, tool, arguments)
            return tool_payload(await session.call_tool(tool, arguments))
        except LithosError as exc:
            return exc

    async def _write(self, session: ToolSession, tool: str, arguments: dict[str, Any]) -> dict:
        """A write by the hub's agent id, registering it first when needed."""
        registered_now = self._registrations == 0 and await self._register(session, 0)
        seen = self._registrations
        try:
            return tool_payload(await session.call_tool(tool, arguments))
        except LithosRefusal as exc:
            if registered_now or exc.code != "agent_not_registered":
                raise
        # Lithos forgot the id since it was registered (a fresh database): once more.
        await self._register(session, seen)
        return tool_payload(await session.call_tool(tool, arguments))

    async def _register(self, session: ToolSession, seen: int) -> bool:
        """Register the agent id unless another call has since ``seen``; True if this one did."""
        async with self._register_lock:
            if self._registrations != seen:
                return False
            arguments = {"id": self._config.agent, "name": AGENT_NAME, "type": AGENT_TYPE}
            tool_payload(await session.call_tool("lithos_agent_register", arguments))
            self._registrations += 1
            return True

    async def open_tasks(self) -> dict[str, TaskRef]:
        """The hub's open finding tasks, by finding key."""
        payload = await self._call("lithos_task_list", {"status": "open", "tags": [FINDING_TAG]})
        return finding_tasks(payload)

    async def decisions(self) -> dict[str, Decision]:
        """What was decided about each finding: its newest completed task."""
        arguments = {"status": "completed", "tags": [FINDING_TAG]}
        return finding_decisions(await self._call("lithos_task_list", arguments))

    async def decision_log(self) -> list[tuple[str, Decision]]:
        """Every completed finding task, once per finding it is about."""
        arguments = {"status": "completed", "tags": [FINDING_TAG]}
        return decision_log(await self._call("lithos_task_list", arguments))

    async def create(self, draft: TaskDraft) -> TaskRef:
        arguments = task_arguments(draft, self._config.agent)
        payload = await self._call("lithos_task_create", arguments, write=True)
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise LithosError("Lithos did not return a task id")
        return TaskRef(id=task_id, title=str(payload.get("title", draft.title)))
