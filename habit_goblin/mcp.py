"""Authenticated MCP adapter over the shared Habit application service."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from typing import Annotated, Any, TypeVar

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import (
    CallToolResult,
    InputRequiredResult,
    TextContent,
    ToolAnnotations,
)
from pydantic import AnyHttpUrl, Field, ValidationError

from habit_goblin.auth import InvalidOwnerTokenError, OwnerTokenCodec
from habit_goblin.dashboard import (
    DESCRIPTION,
    PAGE_META,
    PAGE_TYPE,
    PAGE_URI,
    TIMEZONE_DESCRIPTION,
    TOOL_META,
    dashboard,
    default_timezone,
    page_html,
    summary,
)
from habit_goblin.domain import (
    Cadence,
    EventKind,
    EventPatch,
    HabitPatch,
    ReminderPatch,
    ReviewDecision,
    Transition,
)
from habit_goblin.errors import HabitGoblinError
from habit_goblin.history import (
    HISTORY_DESCRIPTION,
    HISTORY_META,
    LINE,
    history,
)
from habit_goblin.inputs import HabitPatchInput
from habit_goblin.service import HabitService

_HABIT_SCOPE = "habits"
_DEFAULT_ISSUER_URL = AnyHttpUrl("https://habit-goblin.local")
_DEFAULT_RESOURCE_URL = AnyHttpUrl("https://habit-goblin.local/mcp")
_ResultT = TypeVar("_ResultT")
# Clients use these to decide when to ask first. A change that replaces, ends or
# erases something counts as destructive; adding something new does not.
READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, open_world_hint=False
)
ADD = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=False
)
CHANGE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=False
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class HabitMCPServer(MCPServer[None]):
    """Keep Pydantic errors from embedding private request values in tool results."""

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[None, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as error:
            if isinstance(error.__cause__, ValidationError):
                raise ToolError("invalid_tool_arguments") from None
            raise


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
    clock: Callable[[], datetime] = _utc_now,
    lifespan: (
        Callable[[MCPServer[None]], AbstractAsyncContextManager[None]] | None
    ) = None,
) -> MCPServer[None]:
    """Build an authenticated MCP server without caller-controlled identity."""
    server: MCPServer[None] = HabitMCPServer(
        name="orange-habit-goblin",
        title="Orange Habit Goblin",
        description="Owner-scoped habit lifecycle and scheduling tools.",
        version="0.1.0",
        token_verifier=OwnerTokenVerifier(tokens),
        lifespan=lifespan,
        auth=AuthSettings(
            issuer_url=issuer_url,
            resource_server_url=resource_server_url,
            validate_token_resource=False,
            required_scopes=[_HABIT_SCOPE],
        ),
    )

    return register_tools(server, service, _authenticated_owner, clock)


def register_tools(
    server: MCPServer[None],
    service: HabitService,
    owner: Callable[[], str],
    clock: Callable[[], datetime] = _utc_now,
) -> MCPServer[None]:
    """Register the same tools for owner-bound HTTP and private stdio transports."""

    @server.tool(name="habit_create", title="Create a habit", annotations=ADD)
    def create_habit(
        name: str,
        start_date: date,
        target: float,
        target_unit: str,
        frequency_unit: str,
        days_of_week: list[str] | None = None,
        intention: str | None = None,
        smallest_completion_unit: float = 1.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a Habit for the authenticated owner."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.create_habit(
                    owner_id=owner_id,
                    name=name,
                    intention=intention,
                    start_date=start_date,
                    smallest_completion_unit=smallest_completion_unit,
                    idempotency_key=idempotency_key,
                    cadence=Cadence(
                        target=target,
                        target_unit=target_unit,
                        frequency_unit=frequency_unit,
                        days_of_week=tuple(days_of_week or ()),
                    ),
                )
            )
        )

    @server.tool(name="habit_list", title="List habits", annotations=READ)
    def list_habits() -> list[dict[str, Any]]:
        """List every Habit owned by the authenticated owner."""
        owner_id = owner()
        return [
            _as_json(habit)
            for habit in _domain_call(lambda: service.list_habits(owner_id=owner_id))
        ]

    @server.tool(name="habit_export_data", title="Export habit data", annotations=READ)
    def export_owner_data() -> dict[str, Any]:
        """Export the authenticated owner's complete authoritative Habit data."""
        owner_id = owner()
        return _as_json(
            _domain_call(lambda: service.export_owner_data(owner_id=owner_id))
        )

    @server.tool(name="habit_get", title="Open a habit", annotations=READ)
    def get_habit(habit_id: str) -> dict[str, Any]:
        """Get one Habit owned by the authenticated owner."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.get_habit(owner_id=owner_id, habit_id=habit_id)
            )
        )

    @server.tool(name="habit_patch", title="Edit a habit", annotations=CHANGE)
    def patch_habit(habit_id: str, patch: HabitPatchInput) -> dict[str, Any]:
        """Edit an owned habit. Cadence changes take a future effective date."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.patch_habit(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    patch=patch.to_domain(),
                    today=clock().astimezone(UTC).date(),
                )
            )
        )

    @server.tool(
        name="habit_transition",
        title="Pause, resume or archive a habit",
        annotations=CHANGE,
    )
    def transition_habit(
        habit_id: str,
        transition: Transition,
        occurred_at: datetime,
    ) -> dict[str, Any]:
        """Pause, resume, or archive one owned Habit."""
        owner_id = owner()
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

    @server.tool(name="habits_today", title="See what's due today", annotations=READ)
    def today(timezone: str, local_date: date | None = None) -> dict[str, Any]:
        """Evaluate owned Habits on a trusted local calendar date."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.today(
                    owner_id=owner_id,
                    timezone=timezone,
                    local_date=local_date,
                )
            )
        )

    @server.tool(
        name="habit_cadence_history", title="See schedule changes", annotations=READ
    )
    def cadence_history(habit_id: str) -> list[dict[str, Any]]:
        """List effective cadence revisions for one owned Habit."""
        owner_id = owner()
        return [
            _as_json(item)
            for item in _domain_call(
                lambda: service.cadence_history(
                    owner_id=owner_id,
                    habit_id=habit_id,
                )
            )
        ]

    @server.tool(
        name="habit_lifecycle_history",
        title="See pauses and restarts",
        annotations=READ,
    )
    def lifecycle_history(habit_id: str) -> list[dict[str, Any]]:
        """List explicit lifecycle transitions for one owned Habit."""
        owner_id = owner()
        return [
            _as_json(item)
            for item in _domain_call(
                lambda: service.lifecycle_history(
                    owner_id=owner_id,
                    habit_id=habit_id,
                )
            )
        ]

    @server.tool(name="habit_event_record", title="Record a check-off", annotations=ADD)
    def record_event(
        habit_id: str,
        kind: EventKind,
        occurred_at: datetime,
        idempotency_key: str,
        quantity: float | None = None,
        unit: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Record one explicit observation for an owned Habit."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.create_event(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    kind=kind,
                    occurred_at=occurred_at,
                    created_at=clock(),
                    quantity=quantity,
                    unit=unit,
                    note=note,
                    idempotency_key=idempotency_key,
                )
            )
        )

    @server.tool(
        name="habit_events_list", title="List what was recorded", annotations=READ
    )
    def list_events(habit_id: str) -> list[dict[str, Any]]:
        """List explicit observations for an owned Habit."""
        owner_id = owner()
        return [
            _as_json(item)
            for item in _domain_call(
                lambda: service.list_events(owner_id=owner_id, habit_id=habit_id)
            )
        ]

    @server.tool(
        name="habit_event_correct", title="Correct a record", annotations=CHANGE
    )
    def correct_event(
        habit_id: str,
        event_id: str,
        expected_version: int,
        kind: EventKind,
        occurred_at: datetime,
        idempotency_key: str,
        quantity: float | None = None,
        unit: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Replace the correctable facts of one owned observation."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.update_event(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    event_id=event_id,
                    expected_version=expected_version,
                    patch=EventPatch(
                        kind=kind,
                        occurred_at=occurred_at,
                        quantity=quantity,
                        unit=unit,
                        note=note,
                    ),
                    idempotency_key=idempotency_key,
                )
            )
        )

    @server.tool(name="habit_event_delete", title="Delete a record", annotations=CHANGE)
    def delete_event(
        habit_id: str,
        event_id: str,
        expected_version: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Delete one owned observation with a durable retry receipt."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.delete_event(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    event_id=event_id,
                    expected_version=expected_version,
                    idempotency_key=idempotency_key,
                )
            )
        )

    @server.tool(name="habit_review_record", title="Review a habit", annotations=CHANGE)
    def record_review(
        habit_id: str,
        energy_answer: str,
        friction_answer: str,
        decision: ReviewDecision,
        reviewed_at: datetime,
        idempotency_key: str,
        reflection: str | None = None,
        revised_target: float | None = None,
        revised_target_unit: str | None = None,
        revised_frequency_unit: str | None = None,
        revised_days_of_week: list[str] | None = None,
        cadence_effective_on: date | None = None,
    ) -> dict[str, Any]:
        """Record an explicit experiment decision and apply it atomically."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.review_experiment(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    energy_answer=energy_answer,
                    friction_answer=friction_answer,
                    decision=decision,
                    reviewed_at=reviewed_at,
                    today=clock().astimezone(UTC).date(),
                    idempotency_key=idempotency_key,
                    reflection=reflection,
                    revision=(
                        None
                        if revised_target is None
                        else HabitPatch(
                            cadence=Cadence(
                                target=revised_target,
                                target_unit=revised_target_unit or "",
                                frequency_unit=revised_frequency_unit or "",
                                days_of_week=tuple(revised_days_of_week or ()),
                            ),
                            cadence_effective_on=cadence_effective_on,
                        )
                    ),
                )
            )
        )

    @server.tool(name="habit_reviews_list", title="List reviews", annotations=READ)
    def list_reviews(habit_id: str) -> list[dict[str, Any]]:
        """List experiment decisions for an owned Habit."""
        owner_id = owner()
        return [
            _as_json(item)
            for item in _domain_call(
                lambda: service.list_reviews(owner_id=owner_id, habit_id=habit_id)
            )
        ]

    @server.tool(name="habit_review_get", title="Open a review", annotations=READ)
    def get_review(habit_id: str, review_id: str) -> dict[str, Any]:
        """Get one experiment decision for an owned Habit."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.get_review(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    review_id=review_id,
                )
            )
        )

    @server.tool(
        name="habit_review_reflection_purge",
        title="Erase a review's notes",
        annotations=CHANGE,
    )
    def purge_review_reflection(habit_id: str, review_id: str) -> dict[str, Any]:
        """Purge private review prose while retaining decision history."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.clear_review_reflection(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    review_id=review_id,
                )
            )
        )

    @server.tool(
        name="habit_reminder_create", title="Create a reminder", annotations=ADD
    )
    def create_reminder(
        habit_id: str,
        local_time: time,
        timezone: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Create a portable wall-clock reminder for an owned Habit."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.create_reminder(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    local_time=local_time,
                    timezone=timezone,
                    idempotency_key=idempotency_key,
                )
            )
        )

    @server.tool(name="habit_reminders_list", title="List reminders", annotations=READ)
    def list_reminders(habit_id: str) -> list[dict[str, Any]]:
        """List wall-clock reminders for an owned Habit."""
        owner_id = owner()
        return [
            _as_json(item)
            for item in _domain_call(
                lambda: service.list_reminders(owner_id=owner_id, habit_id=habit_id)
            )
        ]

    @server.tool(
        name="habit_reminder_update", title="Change a reminder", annotations=CHANGE
    )
    def update_reminder(
        habit_id: str,
        reminder_id: str,
        expected_version: int,
        local_time: time,
        timezone: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Replace one owned reminder schedule using optimistic concurrency."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.update_reminder(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    reminder_id=reminder_id,
                    expected_version=expected_version,
                    patch=ReminderPatch(local_time=local_time, timezone=timezone),
                    idempotency_key=idempotency_key,
                )
            )
        )

    @server.tool(
        name="habit_reminder_delete", title="Delete a reminder", annotations=CHANGE
    )
    def delete_reminder(
        habit_id: str,
        reminder_id: str,
        expected_version: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Delete one owned reminder with a durable retry receipt."""
        owner_id = owner()
        return _as_json(
            _domain_call(
                lambda: service.delete_reminder(
                    owner_id=owner_id,
                    habit_id=habit_id,
                    reminder_id=reminder_id,
                    expected_version=expected_version,
                    idempotency_key=idempotency_key,
                )
            )
        )

    @server.tool(name="reminders_due", title="See reminders due now", annotations=READ)
    def reminders_due() -> dict[str, Any]:
        """Evaluate due reminder occurrences at the trusted service clock."""
        owner_id = owner()
        return _as_json(_domain_call(lambda: service.reminders_due(owner_id=owner_id)))

    _register_dashboard(server, service, owner)
    _register_history(server, service, owner, clock)
    return server


def _register_dashboard(
    server: MCPServer[None],
    service: HabitService,
    owner: Callable[[], str],
) -> None:
    """Register the dashboard tool and the page a chat draws it with."""

    @server.resource(
        PAGE_URI,
        name="habit-dashboard",
        title="Habit dashboard",
        description="Draws the card that habit_show_dashboard returns.",
        mime_type=PAGE_TYPE,
        meta=PAGE_META,
    )
    def dashboard_page() -> str:
        return page_html()

    @server.tool(
        name="habit_show_dashboard",
        title="Show the dashboard",
        description=DESCRIPTION,
        annotations=READ,
        meta=TOOL_META,
    )
    def show_dashboard(
        timezone: Annotated[str | None, Field(description=TIMEZONE_DESCRIPTION)] = None,
    ) -> CallToolResult:
        """Return today's habits for the page to draw."""
        owner_id = owner()
        evaluation = _domain_call(
            lambda: service.today(
                owner_id=owner_id,
                timezone=timezone or default_timezone(service, owner_id),
            )
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary(evaluation))],
            structured_content=dashboard(evaluation),
        )


def _register_history(
    server: MCPServer[None],
    service: HabitService,
    owner: Callable[[], str],
    clock: Callable[[], datetime],
) -> None:
    """Register the tool that the dashboard page opens its history with."""

    @server.tool(
        name="habit_show_history",
        title="Show the history",
        description=HISTORY_DESCRIPTION,
        annotations=READ,
        meta=HISTORY_META,
    )
    def show_history() -> CallToolResult:
        """Return a year of completions for the page to draw."""
        owner_id = owner()
        return CallToolResult(
            content=[TextContent(type="text", text=LINE)],
            structured_content=_domain_call(
                lambda: history(service, owner_id, clock())
            ),
        )
