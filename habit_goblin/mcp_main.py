"""Deployable streamable-HTTP entry point for the Habit Goblin MCP server."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import keyring
import uvicorn
from pydantic import AnyHttpUrl

from habit_goblin.main import RuntimeConfig
from habit_goblin.mcp import create_mcp_server
from habit_goblin.repository import SqliteHabitRepository
from habit_goblin.service import HabitService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping

    from mcp.server.mcpserver import MCPServer
    from starlette.applications import Starlette

_DEFAULT_ISSUER_URL = "https://habit-goblin.local"
_DEFAULT_RESOURCE_URL = "https://habit-goblin.local/mcp"
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8001
_HOST_REQUIRED = "HABIT_GOBLIN_MCP_HOST is required"
_INVALID_PORT = "HABIT_GOBLIN_MCP_PORT must be an integer from 1 to 65535"


def _port(environment: Mapping[str, str]) -> int:
    value = environment.get("HABIT_GOBLIN_MCP_PORT", str(_DEFAULT_PORT))
    try:
        port = int(value)
    except ValueError as error:
        raise ValueError(_INVALID_PORT) from error
    if not 1 <= port <= 65535:
        raise ValueError(_INVALID_PORT)
    return port


@dataclass(frozen=True)
class McpRuntimeConfig:
    """Validated storage, authentication, and listener configuration."""

    service: RuntimeConfig
    issuer_url: AnyHttpUrl
    resource_server_url: AnyHttpUrl
    host: str
    port: int

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str],
        *,
        credential_reader: Callable[[str, str], str | None] = keyring.get_password,
    ) -> McpRuntimeConfig:
        """Load MCP runtime settings and the shared signing credential."""
        service = RuntimeConfig.from_environment(
            environment,
            credential_reader=credential_reader,
        )
        host = environment.get("HABIT_GOBLIN_MCP_HOST", _DEFAULT_HOST).strip()
        if not host:
            raise ValueError(_HOST_REQUIRED)
        return cls(
            service=service,
            issuer_url=AnyHttpUrl(
                environment.get(
                    "HABIT_GOBLIN_MCP_ISSUER_URL",
                    _DEFAULT_ISSUER_URL,
                )
            ),
            resource_server_url=AnyHttpUrl(
                environment.get(
                    "HABIT_GOBLIN_MCP_RESOURCE_URL",
                    _DEFAULT_RESOURCE_URL,
                )
            ),
            host=host,
            port=_port(environment),
        )


def create_runtime_mcp_app(
    config: McpRuntimeConfig,
    *,
    clock: Callable[[], datetime] | None = None,
) -> Starlette:
    """Compose durable storage and an authenticated streamable-HTTP adapter."""
    config.service.database.parent.mkdir(parents=True, exist_ok=True)
    repository = SqliteHabitRepository(config.service.database)
    runtime_clock = clock or (lambda: datetime.now(UTC))

    @asynccontextmanager
    async def lifespan(_server: MCPServer[None]) -> AsyncIterator[None]:
        try:
            yield None
        finally:
            repository.close()

    return create_mcp_server(
        service=HabitService(repository, clock=runtime_clock),
        tokens=config.service.token_codec(),
        issuer_url=config.issuer_url,
        resource_server_url=config.resource_server_url,
        clock=runtime_clock,
        lifespan=lifespan,
    ).streamable_http_app(
        json_response=True,
        stateless_http=True,
        host=config.host,
    )


def create_mcp_app_from_environment() -> Starlette:
    """Build the MCP ASGI application from process configuration."""
    return create_runtime_mcp_app(McpRuntimeConfig.from_environment(os.environ))


def main() -> None:
    """Run the independently deployable streamable-HTTP MCP service."""
    config = McpRuntimeConfig.from_environment(os.environ)
    uvicorn.run(
        create_runtime_mcp_app(config),
        host=config.host,
        port=config.port,
    )


if __name__ == "__main__":
    main()
