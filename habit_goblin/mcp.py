"""Authenticated MCP adapter over the shared Habit application service."""

from collections.abc import Callable
from dataclasses import asdict
from datetime import date, datetime
from typing import Any, TypeVar

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import AnyHttpUrl

from habit_goblin.auth import InvalidOwnerTokenError, OwnerTokenCodec
from habit_goblin.domain import Cadence, Transition
from habit_goblin.errors import HabitGoblinError
from habit_goblin.service import HabitService

_HABIT_SCOPE = "habits"
_DEFAULT_ISSUER_URL = AnyHttpUrl("https://habit-goblin.local")
_DEFAULT_RESOURCE_URL = AnyHttpUrl("https://habit-goblin.local/mcp")
_ResultT = TypeVar("_ResultT")


class OwnerTokenVerifier:
    """Adapt the service's signed owner token to MCP bearer authentication."""

    def __init__(self, tokens: OwnerTokenCodec) -> None:
        self._tokens = tokens

    async def verify_token(self, token: str) -> AccessToken | None:
        """Return authorization context for a valid owner-bound token."""
        try:
            owner_id = self._tokens.verify(token)
        except InvalidOwnerTokenError:
            return None
        return AccessToken(
            token=token,
            client_id="habit-goblin-mcp",
            scopes=[_HABIT_SCOPE],
            subject=owner_id,
        )


def _authenticated_owner() -> str:
    access_token = get_access_token()
    if access_token is None or not access_token.subject:
        raise ToolError("owner_token_required")
    return access_token.subject


def _domain_call(operation: Callable[[], _ResultT]) -> _ResultT:
    try:
        return operation()
    except HabitGoblinError as error:
        raise ToolError(str(error)) from error


def _as_json(value: Any) -> dict[str, Any]:
    return asdict(value)


def create_mcp_server(
    *,
    service: HabitService,
    tokens: OwnerTokenCodec,
    issuer_url: AnyHttpUrl = _DEFAULT_ISSUER_URL,
    resource_server_url: AnyHttpUrl = _DEFAULT_RESOURCE_URL,
) -> MCPServer[None]:
    """Build an authenticated MCP server without caller-controlled identity."""
    server: MCPServer[None] = MCPServer(
        name="orange-habit-goblin",
        title="Orange Habit Goblin",
        description="Owner-scoped habit lifecycle and scheduling tools.",
        version="0.1.0",
        token_verifier=OwnerTokenVerifier(tokens),
        auth=AuthSettings(
            issuer_url=issuer_url,
            resource_server_url=resource_server_url,
            validate_token_resource=False,
            required_scopes=[_HABIT_SCOPE],
        ),
    )

    @server.tool(name="habit_create")
    def create_habit(
        name: str,
        start_date: date,
        target: float,
        target_unit: str,
        frequency_unit: str,
        days_of_week: list[str] | None = None,
        intention: str | None = None,
        smallest_completion_unit: float = 1.0,
    ) -> dict[str, Any]:
        """Create a Habit for the authenticated owner."""
        owner_id = _authenticated_owner()
        return _as_json(
            _domain_call(
                lambda: service.create_habit(
                    owner_id=owner_id,
                    name=name,
                    intention=intention,
                    start_date=start_date,
                    smallest_completion_unit=smallest_completion_unit,
                    cadence=Cadence(
                        target=target,
                        target_unit=target_unit,
                        frequency_unit=frequency_unit,
                        days_of_week=tuple(days_of_week or ()),
                    ),
                )
            )
        )

    @server.tool(name="habit_get")
    def get_habit(habit_id: str) -> dict[str, Any]:
        """Get one Habit owned by the authenticated owner."""
        owner_id = _authenticated_owner()
        return _as_json(
            _domain_call(
                lambda: service.get_habit(owner_id=owner_id, habit_id=habit_id)
            )
        )

    @server.tool(name="habit_transition")
    def transition_habit(
        habit_id: str,
        transition: Transition,
        occurred_at: datetime,
    ) -> dict[str, Any]:
        """Pause, resume, or archive one owned Habit."""
        owner_id = _authenticated_owner()
        return _as_json(
            _domain_call(
                lambda: service.transition_habit(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    transition=transition,
                    now=occurred_at,
                )
            )
        )

    @server.tool(name="habits_today")
    def today(timezone: str, local_date: date | None = None) -> dict[str, Any]:
        """Evaluate owned Habits on a trusted local calendar date."""
        owner_id = _authenticated_owner()
        return _as_json(
            _domain_call(
                lambda: service.today(
                    owner_id=owner_id,
                    timezone=timezone,
                    local_date=local_date,
                )
            )
        )

    @server.tool(name="habit_cadence_history")
    def cadence_history(habit_id: str) -> list[dict[str, Any]]:
        """List effective cadence revisions for one owned Habit."""
        owner_id = _authenticated_owner()
        return [
            _as_json(item)
            for item in _domain_call(
                lambda: service.cadence_history(
                    owner_id=owner_id,
                    habit_id=habit_id,
                )
            )
        ]

    @server.tool(name="habit_lifecycle_history")
    def lifecycle_history(habit_id: str) -> list[dict[str, Any]]:
        """List explicit lifecycle transitions for one owned Habit."""
        owner_id = _authenticated_owner()
        return [
            _as_json(item)
            for item in _domain_call(
                lambda: service.lifecycle_history(
                    owner_id=owner_id,
                    habit_id=habit_id,
                )
            )
        ]

    return server
