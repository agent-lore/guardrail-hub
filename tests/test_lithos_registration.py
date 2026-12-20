"""The hub registers its Lithos agent id before writing, and reads Lithos's refusals.

A scripted session stands in for the MCP session, and ``LithosStub`` for the
endpoint under the real MCP SDK client: never a real Lithos.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from tests.conftest import LithosStub

from guardrail_hub.config import LithosConfig
from guardrail_hub.errors import LithosError, LithosRefusal
from guardrail_hub.lithos_tasks import (
    AGENT_NAME,
    AGENT_TYPE,
    McpLithosTasks,
    TaskDraft,
    ToolSession,
    refusal,
)

DRAFT = TaskDraft("Split the router", "why", "mini-project", "mini|function_complexity|r")
UNREGISTERED = {"status": "error", "code": "agent_not_registered", "message": "not registered"}


@dataclass
class ScriptedLithos:
    """Answers each tool from a queue of envelopes (default: success) and records calls."""

    answers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    register_delay: float = 0.0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if name == "lithos_agent_register":
            await asyncio.sleep(self.register_delay)  # a slow round trip
        queued = self.answers.get(name) or []
        default = {
            "lithos_agent_register": {"success": True, "created": True},
            "lithos_task_create": {"task_id": "t-1", "title": arguments.get("title")},
            "lithos_task_list": {"tasks": []},
        }[name]
        return SimpleNamespace(structured_content=queued.pop(0) if queued else default)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[ToolSession]:
        yield self

    def tools(self) -> list[str]:
        return [name for name, _ in self.calls]


def _client(lithos: ScriptedLithos) -> McpLithosTasks:
    return McpLithosTasks(LithosConfig(enabled=True, agent="guardrail-hub"), lithos.session)


def test_the_first_write_registers_the_agent_id_once() -> None:
    lithos = ScriptedLithos()
    client = _client(lithos)

    async def run() -> None:
        await client.open_tasks()  # a read: no registration
        await client.create(DRAFT)
        await client.create(DRAFT)

    asyncio.run(run())

    assert lithos.tools() == [
        "lithos_task_list",
        "lithos_agent_register",
        "lithos_task_create",
        "lithos_task_create",
    ]
    assert lithos.calls[1][1] == {"id": "guardrail-hub", "name": AGENT_NAME, "type": AGENT_TYPE}
    assert lithos.calls[2][1]["agent"] == "guardrail-hub"


def test_an_id_lithos_forgot_is_registered_again_and_the_write_retried() -> None:
    lithos = ScriptedLithos()
    client = _client(lithos)
    asyncio.run(client.create(DRAFT))
    lithos.calls.clear()
    lithos.answers["lithos_task_create"] = [UNREGISTERED]  # a fresh database since

    made = asyncio.run(client.create(DRAFT))

    assert made.id == "t-1"
    assert lithos.tools() == ["lithos_task_create", "lithos_agent_register", "lithos_task_create"]


def test_a_refusal_right_after_registering_is_not_retried() -> None:
    lithos = ScriptedLithos(answers={"lithos_task_create": [UNREGISTERED, UNREGISTERED]})

    with pytest.raises(LithosRefusal) as raised:
        asyncio.run(_client(lithos).create(DRAFT))

    assert raised.value.code == "agent_not_registered"
    assert lithos.tools() == ["lithos_agent_register", "lithos_task_create"]


def test_a_refused_registration_stops_the_write() -> None:
    refused = {"status": "error", "code": "invalid_agent_id", "message": "bad id"}
    lithos = ScriptedLithos(answers={"lithos_agent_register": [refused]})

    with pytest.raises(LithosRefusal, match="bad id"):
        asyncio.run(_client(lithos).create(DRAFT))

    assert lithos.tools() == ["lithos_agent_register"]


def test_an_unreachable_lithos_is_unavailable_not_refused() -> None:
    @asynccontextmanager
    async def down() -> AsyncIterator[ToolSession]:
        raise OSError("connection refused")
        yield  # pragma: no cover

    client = McpLithosTasks(LithosConfig(enabled=True, url="http://lithos.test/mcp"), down)

    with pytest.raises(LithosError) as raised:
        asyncio.run(client.create(DRAFT))

    assert not isinstance(raised.value, LithosRefusal)
    assert "http://lithos.test/mcp is unavailable" in str(raised.value)


@pytest.mark.parametrize(
    ("envelope", "expected"),
    [
        (
            {"code": "agent_id_case_mismatch", "message": "use 'garuda'.", "existing_id": "garuda"},
            "use 'garuda'. The hub's id is [lithos] agent in its config. Lithos suggests 'garuda'.",
        ),
        (
            {"code": "invalid_agent_id", "message": "not valid.", "suggested_id": "hub-x"},
            "not valid. The hub's id is [lithos] agent in its config. Lithos suggests 'hub-x'.",
        ),
        (
            {"code": "agent_not_registered", "message": "not registered.", "similar_ids": []},
            "not registered. The hub's id is [lithos] agent in its config.",
        ),
        ({"code": "task_not_found", "message": "no such task"}, "no such task"),
    ],
)
def test_refusals_carry_lithos_message_and_point_at_the_config(
    envelope: dict[str, Any], expected: str
) -> None:
    error = refusal({"status": "error", **envelope})

    assert (str(error), error.code) == (expected, envelope["code"])


def test_overlapping_first_writes_register_once() -> None:
    lithos = ScriptedLithos(register_delay=0.05)
    client = _client(lithos)
    other = TaskDraft("Shorten it", "why", "mini-project", "mini|function_length|r")

    async def run() -> None:
        await asyncio.gather(client.create(DRAFT), client.create(other))

    asyncio.run(run())

    assert lithos.tools().count("lithos_agent_register") == 1
    assert lithos.tools().count("lithos_task_create") == 2


# ── Through the MCP SDK's own session ──────────────────────────────────


def _sdk_client(stub: LithosStub) -> McpLithosTasks:
    config = LithosConfig(enabled=True, url="http://lithos.test/mcp", agent="guardrail-hub")
    return McpLithosTasks(config, http_client=stub.http_client)


def test_the_sdk_session_registers_then_creates() -> None:
    stub = LithosStub()

    made = asyncio.run(_sdk_client(stub).create(DRAFT))

    assert made.id == "stub-task-1"
    assert stub.tools() == ["lithos_agent_register", "lithos_task_create"]


@pytest.mark.parametrize("tool", ["lithos_agent_register", "lithos_task_create"])
def test_a_refusal_through_the_sdk_session_keeps_lithos_reason(tool: str) -> None:
    envelope = {
        "status": "error",
        "code": "invalid_agent_id",
        "message": "Agent id is not valid.",
        "suggested_id": "guardrail-hub-2",
    }
    stub = LithosStub(answers={tool: [envelope]})

    with pytest.raises(LithosRefusal) as raised:
        asyncio.run(_sdk_client(stub).create(DRAFT))

    assert raised.value.code == "invalid_agent_id"
    assert str(raised.value) == (
        "Agent id is not valid. The hub's id is [lithos] agent in its config. "
        + "Lithos suggests 'guardrail-hub-2'."
    )


def test_a_refused_read_through_the_sdk_session_is_a_refusal_too() -> None:
    refused = {"status": "error", "code": "invalid_input", "message": "bad filter"}
    stub = LithosStub(answers={"lithos_task_list": [refused]})

    with pytest.raises(LithosRefusal, match="bad filter"):
        asyncio.run(_sdk_client(stub).open_tasks())
