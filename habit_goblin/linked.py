"""Choose, for each tool call, whose list answers: the person's own or Adepthood's."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from habit_goblin.adepthood import AdepthoodRefusalError, AdepthoodUnavailableError
from habit_goblin.adepthood_habits import MANAGED, AdepthoodHabits
from habit_goblin.mcp import HabitMCPServer, register_tools

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from mcp.server.mcpserver import Context
    from mcp_types import InputRequiredResult

    from habit_goblin.adepthood import AdepthoodClient

NOTICE = (
    "Your Adepthood habits can show here: turn on Habit Goblin in Adepthood under "
    "Settings, Workshop account."
)
# This exports what Habit Goblin itself holds, whoever keeps the habits.
_OWN_LIST_TOOLS = frozenset({"habit_export_data"})
# Every other tool is refused for an Adepthood account, a new one included.
_ADEPTHOOD_TOOLS = frozenset(
    {
        "habits_today",
        "habit_event_record",
        "habit_list",
        "habit_get",
        "habit_events_list",
        "habit_show_dashboard",
        "habit_show_history",
        "reminders_due",
    }
)
# These only look, so a person with their own list isn't kept waiting. The others
# write, and wait longer to be sure of the list: the switch may be newly on.
_LOOKING_TOOLS = _ADEPTHOOD_TOOLS - {"habit_event_record"}
_NOTICE_TOOLS = frozenset({"habits_today", "habit_show_dashboard"})
_NOT_ALLOWED = "not_allowed"
# Adepthood's ways of saying that it doesn't keep this person's list for us: not
# linked, not allowed, switched off, or older than this feature.
_OWN_LIST_CODES = frozenset(
    {"not_linked", _NOT_ALLOWED, "agent_habits_not_found", "not_found"}
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class Link:
    """A way to ask Adepthood, and where to keep whether it answered last time.

    There is no client when the account service sent no note to ask with.
    """

    client: AdepthoodClient | None
    marker: Path
    owner: Callable[[], str]
    clock: Callable[[], datetime] = _utc_now


class LinkedHabitServer(HabitMCPServer):
    """Serve the person's own list, or Adepthood's when a link says it is theirs."""

    _link: Link | None = None

    def follow(self, link: Link) -> None:
        """Ask Adepthood about each call from now on."""
        self._link = link

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[None, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """Answer from the list this person uses."""
        if self._link is None or name in _OWN_LIST_TOOLS:
            return await super().call_tool(name, arguments, context)
        habits, notice = _choose(self._link, looking=name in _LOOKING_TOOLS)
        if habits is not None:
            return await _from_adepthood(self._link, habits, name, arguments)
        result = await super().call_tool(name, arguments, context)
        if notice and name in _NOTICE_TOOLS and isinstance(result, CallToolResult):
            return _with_notice(result)
        return result


def _choose(link: Link, *, looking: bool) -> tuple[AdepthoodHabits | None, bool]:
    """Return the Adepthood account's habits, or none and whether to mention the switch.

    Only the fact that Adepthood answered last time is kept. With it, an outage or a
    missing note is said to be one, so nobody's own list is shown or written in its
    place. Without it, a tool that only looks gives Adepthood less time to answer.
    """
    answered = link.marker.exists()
    try:
        habits = _ask(link, briefly=looking and not answered)
    except AdepthoodRefusalError as refusal:
        if refusal.code in _OWN_LIST_CODES:
            link.marker.unlink(missing_ok=True)
            return None, refusal.code == _NOT_ALLOWED
    except AdepthoodUnavailableError:
        pass
    else:
        link.marker.touch()
        return habits, False
    if answered:
        raise ToolError(str(AdepthoodUnavailableError()))
    return None, False


def _ask(link: Link, *, briefly: bool) -> AdepthoodHabits:
    """Ask whose account this is, and return its habits if they may be used."""
    if link.client is None:
        raise AdepthoodUnavailableError
    zone = link.client.access(briefly=briefly).timezone
    return AdepthoodHabits(link.client, zone, link.clock)


async def _from_adepthood(
    link: Link, habits: AdepthoodHabits, name: str, arguments: dict[str, Any]
) -> CallToolResult | InputRequiredResult:
    """Answer with the same tools over the Adepthood account."""
    if name not in _ADEPTHOOD_TOOLS:
        raise ToolError(MANAGED)
    server = HabitMCPServer(name="habit-goblin")
    register_tools(server, habits, link.owner, link.clock)
    try:
        return await server.call_tool(name, arguments)
    except ToolError as error:
        if not _came_from_an_outage(error):
            raise
    # Said without the usual "Error executing tool", which the card reads as a sure
    # no: a completion may have been recorded before the answer was lost.
    raise ToolError(str(AdepthoodUnavailableError()))


def _came_from_an_outage(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, AdepthoodUnavailableError):
            return True
        error = error.__cause__
    return False


def _with_notice(result: CallToolResult) -> CallToolResult:
    """Add the sentence beside the answer, leaving what the card reads as it was."""
    return result.model_copy(
        update={
            "content": [*result.content, TextContent(type="text", text=NOTICE)],
            "structured_content": {
                **(result.structured_content or {}),
                "notice": NOTICE,
            },
        }
    )
