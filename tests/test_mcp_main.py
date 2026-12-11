"""Runtime tests for the independently deployable MCP server."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import AnyHttpUrl
from starlette.testclient import TestClient

from habit_goblin.main import RuntimeConfig
from habit_goblin.mcp_main import McpRuntimeConfig, create_runtime_mcp_app

NOW = datetime(2026, 12, 11, 9, 29, tzinfo=UTC)


def _config(database: Path) -> McpRuntimeConfig:
    return McpRuntimeConfig(
        service=RuntimeConfig(
            database=database,
            token_secret=b"test-only-runtime-signing-key",
            token_issuer="adepthood",
            token_audience="habit-goblin",
        ),
        issuer_url=AnyHttpUrl("https://adepthood.example"),
        resource_server_url=AnyHttpUrl("https://habits.example/mcp"),
        host="testserver",
        port=8011,
    )


def _headers(config: McpRuntimeConfig, owner_id: str) -> dict[str, str]:
    token = config.service.token_codec().issue(owner_id=owner_id)
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def _request(request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": params,
    }


def _initialize(client: TestClient, headers: dict[str, str]) -> None:
    response = client.post(
        "/mcp",
        headers=headers,
        json=_request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "habit-goblin-test", "version": "1"},
            },
        ),
    )
    assert response.status_code == 200


def _call_tool(
    client: TestClient,
    headers: dict[str, str],
    *,
    request_id: int,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    response = client.post(
        "/mcp",
        headers=headers,
        json=_request(
            request_id,
            "tools/call",
            {"name": name, "arguments": arguments},
        ),
    )
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    structured = result["structuredContent"]
    assert isinstance(structured, dict)
    return structured


def test_mcp_runtime_requires_authentication_and_persists_across_restart(
    tmp_path: Path,
) -> None:
    """Authenticate at the wire boundary and recover MCP-created state."""
    config = _config(tmp_path / "habit-goblin.sqlite3")
    headers = _headers(config, "owner-a")
    initialize = _request(
        1,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "habit-goblin-test", "version": "1"},
        },
    )

    with TestClient(create_runtime_mcp_app(config, clock=lambda: NOW)) as first:
        assert first.post("/mcp", json=initialize).status_code == 401
        _initialize(first, headers)
        created = _call_tool(
            first,
            headers,
            request_id=2,
            name="habit_create",
            arguments={
                "name": "Morning walk",
                "start_date": "2026-12-11",
                "target": 15,
                "target_unit": "minutes",
                "frequency_unit": "per_day",
            },
        )

    with TestClient(create_runtime_mcp_app(config, clock=lambda: NOW)) as restarted:
        _initialize(restarted, headers)
        loaded = _call_tool(
            restarted,
            headers,
            request_id=3,
            name="habit_get",
            arguments={"habit_id": created["id"]},
        )

    assert loaded["name"] == "Morning walk"
    assert loaded["owner_id"] == "owner-a"


def test_mcp_runtime_config_reads_transport_settings(tmp_path: Path) -> None:
    """Load MCP URLs and listener settings from the process environment."""
    config = McpRuntimeConfig.from_environment(
        {
            "HABIT_GOBLIN_DATABASE": str(tmp_path / "db"),
            "HABIT_GOBLIN_MCP_ISSUER_URL": "https://auth.example",
            "HABIT_GOBLIN_MCP_RESOURCE_URL": "https://habits.example/mcp",
            "HABIT_GOBLIN_MCP_HOST": "0.0.0.0",
            "HABIT_GOBLIN_MCP_PORT": "8011",
        },
        credential_reader=lambda *_: "test-only-runtime-signing-key",
    )

    assert str(config.issuer_url) == "https://auth.example/"
    assert str(config.resource_server_url) == "https://habits.example/mcp"
    assert config.host == "0.0.0.0"
    assert config.port == 8011
