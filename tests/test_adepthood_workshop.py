"""The stdio process the gateway starts for one Adepthood-authorized request."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp_types import CallToolResult

from habit_goblin import adepthood_workshop
from habit_goblin.mcp import HabitMCPServer

ORIGIN = "https://adepthood.example"
TOKEN = "header.payload.signature"
TODAY = {"timezone": "UTC", "local_date": "2026-12-18", "habits": []}


class Started:
    """Stand in for the network and for stdio, and keep what main() built."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[httpx2.Request] = []
        self.options: dict[str, Any] = {}
        self.clients: list[httpx2.Client] = []
        self.transport: str | None = None
        self.server_name: str | None = None
        self.tools: set[str] = set()
        self.answer: Any = None
        self.token_while_serving: str | None = None
        build = httpx2.Client

        def client(**options: Any) -> httpx2.Client:
            self.options = options
            http = build(transport=httpx2.MockTransport(self._adepthood), **options)
            self.clients.append(http)
            return http

        def run(server: HabitMCPServer, transport: str) -> None:
            self.transport = transport
            self.server_name = server.name
            self.token_while_serving = os.environ.get("ADEPTHOOD_ACCESS_TOKEN")
            self.tools = {tool.name for tool in asyncio.run(server.list_tools())}
            result = asyncio.run(server.call_tool("habits_today", {}))
            assert isinstance(result, CallToolResult)
            self.answer = result.structured_content

        monkeypatch.setattr(httpx2, "Client", client)
        monkeypatch.setattr(HabitMCPServer, "run", run)

    def _adepthood(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(200, json=TODAY)


def test_main_serves_the_two_tools_over_stdio_as_the_token_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADEPTHOOD_ORIGIN", ORIGIN)
    monkeypatch.setenv("ADEPTHOOD_ACCESS_TOKEN", TOKEN)
    started = Started(monkeypatch)

    adepthood_workshop.main()

    assert started.transport == "stdio"
    assert started.server_name == "habit-goblin-adepthood"
    assert started.tools == {"habits_today", "habit_event_record"}
    assert started.answer == TODAY
    (request,) = started.requests
    assert str(request.url) == "https://adepthood.example/agents/habits/today"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert started.options == {"timeout": 10.0, "follow_redirects": False}
    (http,) = started.clients
    assert http.is_closed
    assert started.token_while_serving is None
    assert "ADEPTHOOD_ACCESS_TOKEN" not in os.environ


@pytest.mark.parametrize(
    "environment",
    [
        {"ADEPTHOOD_ORIGIN": ORIGIN},
        {"ADEPTHOOD_ACCESS_TOKEN": TOKEN},
        {"ADEPTHOOD_ORIGIN": ORIGIN, "ADEPTHOOD_ACCESS_TOKEN": ""},
        *(
            {"ADEPTHOOD_ORIGIN": origin, "ADEPTHOOD_ACCESS_TOKEN": TOKEN}
            for origin in (
                "",
                "http://adepthood.example",
                "adepthood.example",
                "https://adepthood.example/",
                "https://adepthood.example/elsewhere",
                "https://user@adepthood.example",
                "https://adepthood.example\n",
            )
        ),
    ],
)
def test_main_refuses_to_start_without_an_https_origin_and_a_token(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> None:
    monkeypatch.delenv("ADEPTHOOD_ORIGIN", raising=False)
    monkeypatch.delenv("ADEPTHOOD_ACCESS_TOKEN", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    started = Started(monkeypatch)

    with pytest.raises(ValueError, match=r"^Adepthood mode needs") as refusal:
        adepthood_workshop.main()

    assert TOKEN not in str(refusal.value)
    assert started.transport is None
    assert not started.clients


@pytest.mark.asyncio
async def test_the_process_lists_its_tools_and_writes_no_file(tmp_path: Path) -> None:
    """Start the real process as the gateway does; listing tools needs no network."""
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "habit_goblin.adepthood_workshop"],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "WORKSHOP_DATA_DIR": str(tmp_path),
            "ADEPTHOOD_ORIGIN": ORIGIN,
            "ADEPTHOOD_ACCESS_TOKEN": TOKEN,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        },
    )
    async with (
        stdio_client(parameters) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        initialized = await client.initialize()
        tools = (await client.list_tools()).tools

    assert initialized.server_info.name == "habit-goblin-adepthood"
    assert initialized.server_info.version == "0.1.0"
    assert {tool.name for tool in tools} == {"habits_today", "habit_event_record"}
    assert not list(tmp_path.iterdir())
