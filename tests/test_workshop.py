"""Exercise the gateway's per-request stdio child with separate tester stores."""

from __future__ import annotations

import sys
from base64 import b64decode
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client


def _parameters(directory: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "habit_goblin.workshop"],
        cwd=directory,
        env={
            "WORKSHOP_DATA_DIR": str(directory),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        },
    )


async def _call(
    directory: Path, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    parameters = _parameters(directory)
    async with (
        stdio_client(parameters) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        assert name in {tool.name for tool in (await client.list_tools()).tools}
        result = await client.call_tool(name, arguments)
    assert not result.is_error
    assert isinstance(result.structured_content, dict)
    return result.structured_content


@pytest.mark.asyncio
async def test_workshop_introduces_itself_with_an_icon_and_titled_tools(
    tmp_path: Path,
) -> None:
    async with (
        stdio_client(_parameters(tmp_path)) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        handshake = await client.initialize()
        tools = (await client.list_tools()).tools
    # Claude's limits: one inline PNG, 64 to 128 px, under 10 KB, in a serverInfo
    # under about 16,000 characters.
    icon = (handshake.server_info.icons or [])[0]
    png = b64decode(icon.src.removeprefix("data:image/png;base64,"))
    assert png[1:4] == b"PNG"
    assert (int.from_bytes(png[16:20]), int.from_bytes(png[20:24])) == (128, 128)
    assert len(png) < 10_000
    assert len(handshake.server_info.model_dump_json()) < 16_000
    assert "Habit Goblin" in (handshake.instructions or "")
    assert all(tool.title for tool in tools)
    assert all(tool.annotations for tool in tools)


@pytest.mark.asyncio
async def test_workshop_isolates_and_persists_habits(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    created = await _call(
        first,
        "habit_create",
        {
            "name": "Test walk",
            "start_date": "2026-12-12",
            "target": 1,
            "target_unit": "walks",
            "frequency_unit": "per_day",
        },
    )
    assert created["owner_id"] == "first"
    assert (await _call(first, "habit_get", {"habit_id": created["id"]})) == created
    assert (await _call(second, "habit_export_data", {}))["habits"] == []


@pytest.mark.asyncio
async def test_workshop_edits_schedule_and_records_local_observations(
    tmp_path: Path,
) -> None:
    """Use normal tool discovery and explicit observations across a DST boundary."""
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "habit_goblin.workshop"],
        cwd=tmp_path,
        env={
            "WORKSHOP_DATA_DIR": str(tmp_path),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        },
    )
    async with (
        stdio_client(parameters) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        created = await client.call_tool(
            "habit_create",
            {
                "name": "Practice",
                "intention": "Get outside",
                "start_date": "2026-01-01",
                "target": 1,
                "target_unit": "session",
                "frequency_unit": "per_day",
            },
        )
        assert isinstance(created.structured_content, dict)
        habit_id = created.structured_content["id"]
        patched = await client.call_tool(
            "habit_patch",
            {
                "habit_id": habit_id,
                "patch": {
                    "name": "Walk outside",
                    "cadence": {
                        "frequency_unit": "per_week",
                        "days_of_week": ["Mon"],
                        "target": 2,
                        "target_unit": "miles",
                    },
                    "cadence_effective_on": "2099-01-01",
                },
            },
        )
        assert isinstance(patched.structured_content, dict)
        assert patched.structured_content["name"] == "Walk outside"
        assert patched.structured_content["intention"] == "Get outside"
        cleared = await client.call_tool(
            "habit_patch", {"habit_id": habit_id, "patch": {"intention": None}}
        )
        assert isinstance(cleared.structured_content, dict)
        assert cleared.structured_content["intention"] is None

        recorded = await client.call_tool(
            "habit_event_record",
            {
                "habit_id": habit_id,
                "kind": "partial",
                "quantity": 0.5,
                "unit": "miles",
                "occurred_at": "2026-11-01T01:30:00-07:00",
                "idempotency_key": "fall-walk",
            },
        )
        assert not recorded.is_error
        for day, count in [("2026-10-31", 0), ("2026-11-01", 1)]:
            result = await client.call_tool(
                "habits_today", {"timezone": "America/Los_Angeles", "local_date": day}
            )
            assert isinstance(result.structured_content, dict)
            assert len(result.structured_content["habits"][0]["observations"]) == count
        revised = await client.call_tool(
            "habits_today", {"timezone": "UTC", "local_date": "2099-01-05"}
        )
        assert isinstance(revised.structured_content, dict)
        assert (
            revised.structured_content["habits"][0]["rule"]
            == "weekly_scheduled_weekday"
        )
        invalid = await client.call_tool(
            "habit_review_record", {"reflection": "private synthetic reflection"}
        )
        assert invalid.is_error
        assert "private synthetic reflection" not in str(invalid.content)
