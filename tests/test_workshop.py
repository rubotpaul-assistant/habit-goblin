"""Exercise the gateway's per-request stdio child with separate tester stores."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client


async def _call(
    directory: Path, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "habit_goblin.workshop"],
        cwd=directory,
        env={
            "WORKSHOP_DATA_DIR": str(directory),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        },
    )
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
