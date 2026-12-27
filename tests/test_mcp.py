"""MCP adapter tests over the shared owner-scoped application service."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult

from habit_goblin.auth import OwnerTokenCodec
from habit_goblin.mcp import OwnerTokenVerifier, create_mcp_server
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService

if TYPE_CHECKING:
    from collections.abc import Iterator

    from mcp.server.mcpserver import MCPServer

NOW = datetime(2026, 12, 11, 8, 59, tzinfo=UTC)


def _server() -> tuple[MCPServer[None], OwnerTokenCodec]:
    codec = OwnerTokenCodec(secret=b"test-only-owner-token-key", now=lambda: NOW)
    service = HabitService(InMemoryHabitRepository(), clock=lambda: NOW)
    return create_mcp_server(service=service, tokens=codec, clock=lambda: NOW), codec


@contextmanager
def _authenticated(owner_id: str) -> Iterator[None]:
    access_token = AccessToken(
        token="redacted-test-token",
        client_id="habit-goblin-test-client",
        scopes=["habits"],
        subject=owner_id,
    )
    token = auth_context_var.set(AuthenticatedUser(access_token))
    try:
        yield
    finally:
        auth_context_var.reset(token)


def _call(
    server: MCPServer[None],
    tool: str,
    arguments: dict[str, object],
    *,
    owner_id: str | None,
) -> CallToolResult:
    if owner_id is None:
        result = asyncio.run(server.call_tool(tool, arguments))
    else:
        with _authenticated(owner_id):
            result = asyncio.run(server.call_tool(tool, arguments))
    assert isinstance(result, CallToolResult)
    return result


def test_mcp_token_verifier_binds_valid_token_to_owner() -> None:
    """Convert the shared signed owner token into MCP authorization context."""
    _server_instance, codec = _server()
    verifier = OwnerTokenVerifier(codec)

    valid = asyncio.run(
        verifier.verify_token(codec.issue(owner_id="adepthood:user:42"))
    )
    invalid = asyncio.run(verifier.verify_token("not-a-token"))

    assert valid is not None
    assert valid.subject == "adepthood:user:42"
    assert valid.scopes == ["habits"]
    assert invalid is None


def test_mcp_tools_never_accept_a_caller_selected_owner() -> None:
    """Keep identity exclusively in authenticated MCP transport context."""
    server, _codec = _server()
    tools = asyncio.run(server.list_tools())

    assert {tool.name for tool in tools} == {
        "habit_create",
        "habit_list",
        "habit_export_data",
        "habit_get",
        "habit_patch",
        "habit_transition",
        "habits_today",
        "habit_cadence_history",
        "habit_lifecycle_history",
        "habit_event_record",
        "habit_events_list",
        "habit_event_correct",
        "habit_event_delete",
        "habit_review_record",
        "habit_reviews_list",
        "habit_review_get",
        "habit_review_reflection_purge",
        "habit_reminder_create",
        "habit_reminders_list",
        "habit_reminder_update",
        "habit_reminder_delete",
        "reminders_due",
        "habit_show_dashboard",
        "habit_show_history",
    }
    assert all("owner_id" not in tool.input_schema["properties"] for tool in tools)


def test_mcp_export_is_bound_to_authenticated_owner() -> None:
    """Expose the same portable owner snapshot through the agentic interface."""
    server, _codec = _server()
    created = _call(
        server,
        "habit_create",
        {
            "name": "Morning walk",
            "start_date": "2026-12-11",
            "target": 15,
            "target_unit": "minutes",
            "frequency_unit": "per_day",
        },
        owner_id="owner-a",
    )
    assert created.structured_content is not None

    exported = _call(server, "habit_export_data", {}, owner_id="owner-a")
    other = _call(server, "habit_export_data", {}, owner_id="owner-b")

    assert exported.structured_content is not None
    assert exported.structured_content["format"] == "habit-goblin-export"
    habits = exported.structured_content["habits"]
    assert isinstance(habits, list)
    assert habits[0]["habit"]["id"] == created.structured_content["id"]
    assert other.structured_content == {
        "format": "habit-goblin-export",
        "format_version": 1,
        "habits": [],
    }


def test_mcp_lifecycle_and_today_are_owner_scoped() -> None:
    """Exercise lifecycle and recurrence tools through the MCP tool manager."""
    server, _codec = _server()
    created = _call(
        server,
        "habit_create",
        {
            "name": "Morning walk",
            "start_date": "2026-12-11",
            "target": 15,
            "target_unit": "minutes",
            "frequency_unit": "per_day",
            "idempotency_key": "mcp-create-1",
        },
        owner_id="owner-a",
    )
    assert created.structured_content is not None
    habit_id = str(created.structured_content["id"])
    replayed = _call(
        server,
        "habit_create",
        {
            "name": "Morning walk",
            "start_date": "2026-12-11",
            "target": 15,
            "target_unit": "minutes",
            "frequency_unit": "per_day",
            "idempotency_key": "mcp-create-1",
        },
        owner_id="owner-a",
    )
    listed = _call(server, "habit_list", {}, owner_id="owner-a")
    assert replayed.structured_content is not None
    assert replayed.structured_content["id"] == habit_id
    assert listed.structured_content == {"result": [created.structured_content]}

    paused = _call(
        server,
        "habit_transition",
        {
            "habit_id": habit_id,
            "transition": "pause",
            "occurred_at": "2026-12-11T08:59:00Z",
        },
        owner_id="owner-a",
    )
    today = _call(
        server,
        "habits_today",
        {"timezone": "America/Los_Angeles", "local_date": "2026-12-11"},
        owner_id="owner-a",
    )
    with pytest.raises(ToolError, match=r"habit_forbidden$"):
        _call(
            server,
            "habit_get",
            {"habit_id": habit_id},
            owner_id="owner-b",
        )

    assert paused.structured_content is not None
    assert paused.structured_content["changed"] is True
    assert today.structured_content is not None
    habits = today.structured_content["habits"]
    assert isinstance(habits, list)
    assert habits[0]["rule"] == "paused"


def test_mcp_requires_transport_authentication() -> None:
    """Fail closed when a tool is invoked without authenticated transport state."""
    server, _codec = _server()

    with pytest.raises(ToolError, match=r"owner_token_required$"):
        _call(
            server,
            "habits_today",
            {"timezone": "UTC", "local_date": date(2026, 12, 11).isoformat()},
            owner_id=None,
        )


def test_mcp_event_review_and_reminder_tools_preserve_owner_and_privacy() -> None:
    """Reuse domain idempotency while keeping private records owner-scoped."""
    server, _codec = _server()
    created = _call(
        server,
        "habit_create",
        {
            "name": "Morning walk",
            "start_date": "2026-12-11",
            "target": 15,
            "target_unit": "minutes",
            "frequency_unit": "per_day",
        },
        owner_id="owner-a",
    )
    assert created.structured_content is not None
    habit_id = str(created.structured_content["id"])
    event_payload: dict[str, object] = {
        "habit_id": habit_id,
        "kind": "completion",
        "occurred_at": "2026-12-11T08:55:00Z",
        "quantity": 15,
        "unit": "minutes",
        "note": "private event note",
        "idempotency_key": "event-1",
    }
    event = _call(
        server,
        "habit_event_record",
        event_payload,
        owner_id="owner-a",
    )
    event_replay = _call(
        server,
        "habit_event_record",
        event_payload,
        owner_id="owner-a",
    )
    review_payload: dict[str, object] = {
        "habit_id": habit_id,
        "energy_answer": "steady",
        "friction_answer": "calendar helped",
        "decision": "keep",
        "reviewed_at": "2026-12-11T08:56:00Z",
        "reflection": "private review prose",
        "idempotency_key": "review-1",
    }
    review = _call(
        server,
        "habit_review_record",
        review_payload,
        owner_id="owner-a",
    )
    assert review.structured_content is not None
    review_id = str(review.structured_content["id"])
    purged = _call(
        server,
        "habit_review_reflection_purge",
        {"habit_id": habit_id, "review_id": review_id},
        owner_id="owner-a",
    )
    review_replay = _call(
        server,
        "habit_review_record",
        review_payload,
        owner_id="owner-a",
    )
    reminder_payload: dict[str, object] = {
        "habit_id": habit_id,
        "local_time": "00:59:00",
        "timezone": "America/Los_Angeles",
        "idempotency_key": "reminder-1",
    }
    reminder = _call(
        server,
        "habit_reminder_create",
        reminder_payload,
        owner_id="owner-a",
    )
    reminder_replay = _call(
        server,
        "habit_reminder_create",
        reminder_payload,
        owner_id="owner-a",
    )
    due = _call(server, "reminders_due", {}, owner_id="owner-a")

    assert event.structured_content is not None
    assert event_replay.structured_content is not None
    assert event_replay.structured_content["id"] == event.structured_content["id"]
    assert event_replay.structured_content["replayed"] is True
    assert purged.structured_content is not None
    assert review_replay.structured_content is not None
    assert purged.structured_content["reflection"] is None
    assert review_replay.structured_content["reflection"] is None
    assert review_replay.structured_content["replayed"] is True
    assert reminder.structured_content is not None
    assert reminder_replay.structured_content is not None
    assert reminder_replay.structured_content["id"] == reminder.structured_content["id"]
    assert reminder_replay.structured_content["replayed"] is True
    assert due.structured_content is not None
    assert len(due.structured_content["dispatches"]) == 1

    with pytest.raises(ToolError, match=r"habit_forbidden$"):
        _call(
            server,
            "habit_events_list",
            {"habit_id": habit_id},
            owner_id="owner-b",
        )
