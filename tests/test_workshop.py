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
