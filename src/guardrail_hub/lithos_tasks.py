"""The one Lithos seam: find and create tasks for guardrail findings.

This is the hub's only write to an outside service, so it stays narrow: list
the open tasks the hub filed (to show a link instead of a duplicate button)
and create one task. Every call opens a short MCP session over streamable
HTTP with a deadline; any transport or protocol failure becomes a
``LithosError`` the views render as a badge, never a 500.

Each task carries both ``project:<slug>`` and ``metadata.project`` (Lithos
agents query by either), plus the finding's identity in
``metadata.guardrail_finding`` so the hub can recognise its own tasks.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from guardrail_hub.config import LithosConfig
from guardrail_hub.errors import LithosError

FINDING_TAG = "guardrail-finding"
FINDING_KEY = "guardrail_finding"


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


class LithosTasks(Protocol):
    """What the views need from Lithos (the tests supply a fake)."""

    async def open_tasks(self) -> dict[str, TaskRef]: ...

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
        raise LithosError(str(value.get("message") or value.get("code") or "error"))
    return value


def finding_tasks(payload: Mapping[str, Any]) -> dict[str, TaskRef]:
    """Open tasks by finding key; malformed entries (Lithos data is untrusted) are skipped."""
    tasks = payload.get("tasks")
    found: dict[str, TaskRef] = {}
    for task in tasks if isinstance(tasks, list) else []:
        metadata = task.get("metadata") if isinstance(task, dict) else None
        key = metadata.get(FINDING_KEY) if isinstance(metadata, dict) else None
        if isinstance(key, str) and isinstance(task.get("id"), str) and task["id"]:
            found[key] = TaskRef(id=task["id"], title=str(task.get("title", "")))
    return found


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


class McpLithosTasks:
    """``LithosTasks`` over the Lithos MCP endpoint."""

    def __init__(self, config: LithosConfig) -> None:
        self._config = config

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            async with asyncio.timeout(self._config.timeout_s):
                async with streamable_http_client(self._config.url) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool(tool, arguments)
        except LithosError:
            raise
        except Exception as exc:  # transport, protocol and timeout failures alike
            raise LithosError(f"Lithos at {self._config.url} is unavailable") from exc
        return tool_payload(result)

    async def open_tasks(self) -> dict[str, TaskRef]:
        """The hub's open finding tasks, by finding key."""
        payload = await self._call("lithos_task_list", {"status": "open", "tags": [FINDING_TAG]})
        return finding_tasks(payload)

    async def create(self, draft: TaskDraft) -> TaskRef:
        payload = await self._call("lithos_task_create", task_arguments(draft, self._config.agent))
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise LithosError("Lithos did not return a task id")
        return TaskRef(id=task_id, title=str(payload.get("title", draft.title)))
