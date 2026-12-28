"""The dashboard and history tools, their data and the page that draws them."""

from __future__ import annotations

import asyncio
import hashlib
import re
import sys
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, TextResourceContents

from habit_goblin.dashboard import (
    DESCRIPTION,
    LINK,
    PAGE_META,
    PAGE_TYPE,
    PAGE_URI,
    dashboard,
    default_timezone,
    page_html,
    summary,
)
from habit_goblin.domain import (
    Cadence,
    EventKind,
    EventPatch,
    TodayEvaluation,
    Transition,
)
from habit_goblin.history import HISTORY_DESCRIPTION, LINE, history
from habit_goblin.mcp import HabitMCPServer, register_tools
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService

# The page is built in Geoffe-Ga/geoffe-gallinger (workshop-dashboard/). Copy a new
# build here and update this hash together; don't edit the copy.
PAGE_SHA256 = "4ef94f19ae7837a6e775f34af493ef01b1efdd92de335dba36460156f4ea3c81"
TOOL = "habit_show_dashboard"
HISTORY_TOOL = "habit_show_history"
OWNER = "owner-a"
PACIFIC = "America/Los_Angeles"
# Friday, December 11 in UTC and still Thursday in Los Angeles.
NOW = datetime(2026, 12, 11, 4, 30, tzinfo=UTC)
DAILY = Cadence.daily(target=1, target_unit="time")
SEE = {"label": "See my habits", "say": "Show me my habits."}
CHECK_OFF = {"label": "Check one off", "say": "I'd like to check off a habit."}


def _service() -> HabitService:
    return HabitService(InMemoryHabitRepository(), clock=lambda: NOW)


def _add(
    service: HabitService,
    name: str,
    *kinds: EventKind,
    cadence: Cadence = DAILY,
) -> str:
    """Create a habit and record these observations in order, all today."""
    habit_id = service.create_habit(
        owner_id=OWNER,
        name=name,
        intention="private intention",
        start_date=date(2026, 1, 1),
        cadence=cadence,
    ).id
    for minute, kind in enumerate(kinds):
        service.create_event(
            owner_id=OWNER,
            habit_id=habit_id,
            kind=kind,
            occurred_at=NOW.replace(minute=minute),
            created_at=NOW,
            note="private note",
            idempotency_key=f"{habit_id}-{minute}",
        )
    return habit_id


def _today(service: HabitService, timezone: str = "UTC") -> TodayEvaluation:
    return service.today(owner_id=OWNER, timezone=timezone)


def _call(
    service: HabitService, tool: str, arguments: dict[str, Any], owner: str = OWNER
) -> CallToolResult:
    server = register_tools(
        HabitMCPServer(name="test", version="0"), service, lambda: owner, lambda: NOW
    )
    result = asyncio.run(server.call_tool(tool, arguments))
    assert isinstance(result, CallToolResult)
    return result


def _show(service: HabitService, **arguments: object) -> CallToolResult:
    return _call(service, TOOL, arguments)


def _bubbles(data: dict[str, Any]) -> list[tuple[str, str]]:
    return [(bubble["label"], bubble["value"]) for bubble in data["bubbles"]]


def test_the_page_is_an_unedited_copy() -> None:
    """Every goblin ships the same page."""
    assert hashlib.sha256(page_html().encode()).hexdigest() == PAGE_SHA256


def test_a_day_with_one_habit_left() -> None:
    """Show the open habit first, then the finished ones."""
    service = _service()
    _add(service, "Walk", EventKind.COMPLETION)
    _add(service, "Stretch", EventKind.COMPLETION)
    _add(service, "Read")

    evaluation = _today(service)

    assert dashboard(evaluation) == {
        "version": 1,
        "goblin": "habit",
        "empty": False,
        "main": {"value": "2 of 3", "label": "done today"},
        "line": "Read, whenever you like",
        "bubbles": [
            {"glyph": "shoe", "value": "Open", "label": "Read"},
            {"glyph": "mat", "value": "Done", "label": "Stretch"},
            {"glyph": "book", "value": "Done", "label": "Walk"},
        ],
        "action": CHECK_OFF,
        "link": LINK,
    }
    assert summary(evaluation) == (
        f"2 of 3 done today (Dec 11). Open: Read. Dashboard: {LINK}"
    )


@pytest.mark.parametrize("has_habits", [True, False])
def test_a_day_with_nothing_due(has_habits: bool) -> None:
    """A new account and a day off look the same, and neither is a miss."""
    service = _service()
    if has_habits:
        monday = Cadence.weekly(target=1, target_unit="time", days_of_week=("Mon",))
        _add(service, "Laundry", cadence=monday)

    data = dashboard(_today(service))

    assert data["empty"] is True
    assert data["main"] is None
    assert data["line"] == "Nothing due today"
    assert data["bubbles"] == []
    assert data["action"] == SEE
    assert summary(_today(service)) == f"Nothing due today (Dec 11). Dashboard: {LINK}"


def test_everything_done() -> None:
    """The button leads to the whole list once nothing is open."""
    service = _service()
    _add(service, "Read", EventKind.COMPLETION)

    data = dashboard(_today(service))

    assert data["main"]["value"] == "1 of 1"
    assert data["line"] == "All done for today"
    assert data["action"] == SEE
    assert summary(_today(service)) == f"1 of 1 done today (Dec 11). Dashboard: {LINK}"


@pytest.mark.parametrize(
    ("kinds", "value", "main"),
    [
        ([], "Open", "0 of 1"),
        ([EventKind.SKIP], "Open", "0 of 1"),
        ([EventKind.MISS], "Open", "0 of 1"),
        ([EventKind.PARTIAL], "Partly", "0 of 1"),
        ([EventKind.PARTIAL, EventKind.MISS], "Partly", "0 of 1"),
        ([EventKind.INTENTIONAL_REST, EventKind.PARTIAL], "Partly", "0 of 1"),
        ([EventKind.PARTIAL, EventKind.COMPLETION], "Done", "1 of 1"),
        ([EventKind.COMPLETION, EventKind.INTENTIONAL_REST], "Done", "1 of 1"),
    ],
)
def test_what_was_recorded_names_the_bubble(
    kinds: list[EventKind], value: str, main: str
) -> None:
    """Use one calm word for each habit; a partial isn't counted as done."""
    service = _service()
    _add(service, "Read", *kinds)

    data = dashboard(_today(service))

    assert _bubbles(data) == [("Read", value)]
    assert data["main"]["value"] == main


def test_a_habit_already_decided_about_never_leads() -> None:
    """Something skipped today stays open, behind one with nothing recorded."""
    service = _service()
    _add(service, "Read", EventKind.SKIP)
    _add(service, "Walk")

    data = dashboard(_today(service))

    assert _bubbles(data) == [("Walk", "Open"), ("Read", "Open")]
    assert data["line"] == "Walk, whenever you like"


def test_a_rest_leaves_the_total() -> None:
    """A resting habit is shown last and counted nowhere."""
    service = _service()
    _add(service, "Bike", EventKind.INTENTIONAL_REST)
    _add(service, "Read", EventKind.COMPLETION)
    _add(service, "Walk", EventKind.PARTIAL)

    data = dashboard(_today(service))

    assert data["main"]["value"] == "1 of 2"
    assert _bubbles(data) == [("Walk", "Partly"), ("Read", "Done"), ("Bike", "Resting")]
    assert data["line"] == "Walk, whenever you like"


def test_a_day_of_rest() -> None:
    """Resting everything is its own answer, not a score of nothing."""
    service = _service()
    _add(service, "Bike", EventKind.PARTIAL, EventKind.INTENTIONAL_REST)

    data = dashboard(_today(service))

    assert data["empty"] is True
    assert data["main"] is None
    assert data["line"] == "Resting today"
    assert data["action"] == SEE


def test_a_completion_counts_when_the_habit_is_not_due() -> None:
    """Something done on a day off, or before a pause, still counts."""
    service = _service()
    monday = Cadence.weekly(target=1, target_unit="time", days_of_week=("Mon",))
    _add(service, "Laundry", EventKind.COMPLETION, cadence=monday)
    _add(service, "Mop", EventKind.PARTIAL, cadence=monday)
    paused = _add(service, "Walk", EventKind.COMPLETION)
    service.transition_habit(
        owner_id=OWNER, habit_id=paused, transition=Transition.PAUSE, now=NOW
    )

    data = dashboard(_today(service))

    assert data["main"]["value"] == "2 of 2"
    assert _bubbles(data) == [("Laundry", "Done"), ("Walk", "Done")]


def test_many_long_names_stay_short() -> None:
    """Cut between words, keep three bubbles and count the rest."""
    service = _service()
    _add(service, "Alphabetize\n the  spice drawer again")
    _add(service, "Bookbindinganddecoupage")
    _add(service, "Call twenty-two people")
    _add(service, "Draw")

    data = dashboard(_today(service))

    assert _bubbles(data) == [
        ("Alphabetize the spice…", "Open"),
        ("Bookbindinganddecoupa…", "Open"),
        ("Call twenty-two people", "Open"),
    ]
    assert data["line"] == "Alphabetize the…, whenever you like"
    assert summary(_today(service)) == (
        "0 of 4 done today (Dec 11). Open: Alphabetize the spice…, "
        f"Bookbindinganddecoupa…, Call twenty-two people and 1 more. Dashboard: {LINK}"
    )


def test_the_tool_only_reads_and_keeps_notes_private() -> None:
    """Change nothing, and show names and single words alone."""
    service = _service()
    _add(service, "Read", EventKind.PARTIAL, EventKind.SKIP, EventKind.MISS)
    before = service.export_owner_data(owner_id=OWNER)

    result = _show(service, timezone="UTC")

    assert service.export_owner_data(owner_id=OWNER) == before
    assert result.structured_content == dashboard(_today(service))
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == summary(_today(service))
    shown = result.model_dump_json().casefold()
    for word in ("private", "miss", "skip", "overdue", "streak"):
        assert word not in shown


def test_today_follows_the_given_zone_then_the_reminders_then_utc() -> None:
    """Show Thursday's habit in Los Angeles while UTC is already on Friday."""
    service = _service()
    thursday = Cadence.weekly(target=1, target_unit="time", days_of_week=("Thu",))
    habit_id = _add(service, "Read", cadence=thursday)

    assert default_timezone(service, OWNER) == "UTC"
    assert _show(service).structured_content["empty"] is True
    assert _show(service, timezone=PACIFIC).structured_content["empty"] is False

    for index, zone in enumerate(("Asia/Tokyo", PACIFIC, PACIFIC)):
        service.create_reminder(
            owner_id=OWNER,
            habit_id=habit_id,
            local_time=time(8 + index),
            timezone=zone,
            idempotency_key=f"reminder-{index}",
        )
    assert default_timezone(service, OWNER) == PACIFIC
    assert _show(service).structured_content["empty"] is False
    assert _show(service, timezone="Asia/Tokyo").structured_content["empty"] is True


def test_an_unknown_zone_is_the_usual_error() -> None:
    """Refuse it with the same code as habits_today."""
    with pytest.raises(ToolError, match=r"timezone_invalid$"):
        _show(_service(), timezone="Mars/Olympus")


def test_a_chat_can_show_the_card(tmp_path: Path) -> None:
    """Follow the tool to its page the way an MCP Apps host does."""

    async def follow() -> None:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "habit_goblin.workshop"],
            cwd=tmp_path,
            env={
                "WORKSHOP_DATA_DIR": str(tmp_path),
                "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            },
        )
        async with stdio_client(parameters) as pipes, ClientSession(*pipes) as client:
            handshake = await client.initialize()
            assert f"{TOOL} draws" in (handshake.instructions or "")
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            tool = tools[TOOL]
            assert tool.title == "Show the dashboard"
            assert tool.description == DESCRIPTION
            assert tool.meta == {"ui": {"resourceUri": PAGE_URI}}
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint
            assert "required" not in tool.input_schema

            resources = (await client.list_resources()).resources
            assert [str(resource.uri) for resource in resources] == [PAGE_URI]
            page = (await client.read_resource(PAGE_URI)).contents[0]
            assert isinstance(page, TextResourceContents)
            assert page.mime_type == PAGE_TYPE
            assert page.meta == PAGE_META
            assert page.text == page_html()

            result = await client.call_tool(TOOL, {})
            assert not result.is_error
            assert result.structured_content["line"] == "Nothing due today"
            refused = await client.call_tool(TOOL, {"timezone": "Mars/Olympus"})
            assert refused.is_error

            tool = tools[HISTORY_TOOL]
            assert tool.title == "Show the history"
            assert tool.description == HISTORY_DESCRIPTION
            assert tool.meta == {"ui": {"visibility": ["app"]}}
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint
            assert tool.input_schema["properties"] == {}
            result = await client.call_tool(HISTORY_TOOL, {})
            assert not result.is_error
            assert result.structured_content["series"] == []

    asyncio.run(follow())


def _record(
    service: HabitService,
    habit_id: str,
    *moments: datetime,
    kind: EventKind = EventKind.COMPLETION,
) -> list[str]:
    """Record made-up observations, with something private in every other field."""
    return [
        service.create_event(
            owner_id=OWNER,
            habit_id=habit_id,
            kind=kind,
            occurred_at=moment,
            created_at=NOW,
            quantity=77,
            unit="private unit",
            note="private note",
            idempotency_key=f"{habit_id}-{kind}-{moment}",
        ).id
        for moment in moments
    ]


def _done(service: HabitService) -> dict[str, list[str]]:
    data = history(service, OWNER, NOW)
    return {series["name"]: series["done"] for series in data["series"]}


def test_history_lists_when_each_habit_was_done() -> None:
    """Draw each habit in its listed order, oldest completion first."""
    service = _service()
    walk = _add(service, "Walk")
    _add(service, "Stretch")
    _add(service, "Draw")
    _add(service, "Read")
    # Recorded out of order, with two on one day and a gap of a week.
    evening = datetime(2026, 12, 3, 20, 15, tzinfo=timezone(timedelta(hours=-8)))
    _record(service, walk, NOW, evening, NOW - timedelta(hours=3))

    assert history(service, OWNER, NOW) == {
        "version": 1,
        "goblin": "habit",
        "kind": "days",
        "series": [
            {"id": "habit-1", "name": "Draw", "glyph": "shoe", "done": []},
            {"id": "habit-2", "name": "Read", "glyph": "mat", "done": []},
            {"id": "habit-3", "name": "Stretch", "glyph": "book", "done": []},
            {
                "id": "habit-4",
                "name": "Walk",
                "glyph": "shoe",
                "done": [
                    "2026-12-04T04:15:00Z",
                    "2026-12-11T01:30:00Z",
                    "2026-12-11T04:30:00Z",
                ],
            },
        ],
    }


def test_history_counts_completions_alone() -> None:
    """Leave out other observations, and completions corrected away or deleted."""
    service = _service()
    habit_id = _add(service, "Read")
    for kind in EventKind:
        if kind is not EventKind.COMPLETION:
            _record(service, habit_id, NOW, kind=kind)
    corrected, deleted, _ = _record(
        service, habit_id, *(NOW - timedelta(days=back) for back in (3, 2, 1))
    )
    service.update_event(
        owner_id=OWNER,
        habit_id=habit_id,
        event_id=corrected,
        expected_version=0,
        patch=EventPatch(kind=EventKind.PARTIAL),
        idempotency_key="correction",
    )
    service.delete_event(
        owner_id=OWNER,
        habit_id=habit_id,
        event_id=deleted,
        expected_version=0,
        idempotency_key="deletion",
    )

    assert _done(service) == {"Read": ["2026-12-10T04:30:00Z"]}
    assert [
        f"{event.occurred_at:%Y-%m-%dT%H:%M:%SZ}"
        for event in service.list_events(owner_id=OWNER, habit_id=habit_id)
        if event.kind is EventKind.COMPLETION
    ] == _done(service)["Read"]


def test_history_covers_the_365_days_up_to_now() -> None:
    """Start just inside a year ago, and leave out what hasn't happened yet."""
    service = _service()
    habit_id = _add(service, "Read")
    second = timedelta(seconds=1)
    year = timedelta(days=365)
    _record(service, habit_id, NOW - year, NOW - year + second, NOW, NOW + second)

    assert _done(service) == {"Read": ["2025-12-11T04:30:01Z", "2026-12-11T04:30:00Z"]}


def test_history_keeps_a_paused_habit_and_drops_an_archived_one() -> None:
    """Archiving puts a habit away, and pausing doesn't."""
    service = _service()
    for name, transition in (
        ("Bike", Transition.ARCHIVE),
        ("Walk", Transition.PAUSE),
    ):
        habit_id = _add(service, name, EventKind.COMPLETION)
        service.transition_habit(
            owner_id=OWNER, habit_id=habit_id, transition=transition, now=NOW
        )

    data = history(service, OWNER, NOW)

    assert [(series["id"], series["name"]) for series in data["series"]] == [
        ("habit-1", "Walk")
    ]
    assert _done(service) == {"Walk": ["2026-12-11T04:00:00Z"]}


def test_history_only_reads_and_keeps_everything_else_private() -> None:
    """Change nothing, show names and moments alone, and stay with the owner."""
    service = _service()
    name = "Alphabetize\n the  spice drawer again"
    habit_id = _add(service, name, EventKind.COMPLETION)
    _record(service, habit_id, NOW)
    service.create_reminder(
        owner_id=OWNER,
        habit_id=habit_id,
        local_time=time(8),
        timezone=PACIFIC,
        idempotency_key="reminder",
    )
    before = service.export_owner_data(owner_id=OWNER)

    result = _call(service, HISTORY_TOOL, {})

    assert service.export_owner_data(owner_id=OWNER) == before
    assert result.structured_content == history(service, OWNER, NOW)
    assert result.structured_content["series"][0]["name"] == " ".join(name.split())
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == LINE
    shown = result.model_dump_json().casefold()
    for word in ("private", "77", "angeles", OWNER, habit_id):
        assert word not in shown
    other = _call(service, HISTORY_TOOL, {}, owner="owner-b")
    assert other.structured_content["series"] == []


def test_a_read_only_grant_can_call_both_tools() -> None:
    """The hosted gateway asks for the write scope unless a tool is listed there."""
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    (listed,) = re.findall(r'WORKSHOP_READ_TOOLS="([^"]+)"', dockerfile.read_text())
    assert {TOOL, HISTORY_TOOL} <= set(listed.split(","))
