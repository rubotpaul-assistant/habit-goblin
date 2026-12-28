"""An Adepthood account's habits in the shapes the tools and the card already have."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult

from habit_goblin.adepthood_habits import (
    AMOUNT_REQUIRED,
    MANAGED,
    UNIT_MISMATCH,
    AdepthoodHabits,
)
from habit_goblin.dashboard import dashboard, page_html, summary
from habit_goblin.domain import Cadence
from habit_goblin.errors import HabitGoblinError
from habit_goblin.history import history
from habit_goblin.mcp import HabitMCPServer, register_tools
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService
from tests.fake_adepthood import NOW, PACIFIC, FakeAdepthood, goal

OWNER = "owner-a"
WEEKLY = goal(2.0, frequency_unit="per_week", target_unit="walks")


def _habits(adepthood: FakeAdepthood) -> AdepthoodHabits:
    return AdepthoodHabits(
        adepthood.client(), ZoneInfo(adepthood.zone.key), lambda: adepthood.now
    )


def _call(service: HabitService, tool: str, **arguments: Any) -> Any:
    """Call a tool as a chat does, and return what it answers with."""
    server = register_tools(
        HabitMCPServer(name="test", version="0"), service, lambda: OWNER, lambda: NOW
    )
    result = asyncio.run(server.call_tool(tool, arguments))
    assert isinstance(result, CallToolResult)
    assert isinstance(result.structured_content, dict)
    return result.structured_content.get("result", result.structured_content)


def _today(adepthood: FakeAdepthood, **arguments: Any) -> dict[str, Any]:
    answer = _call(
        _habits(adepthood), "habits_today", **{"timezone": PACIFIC} | arguments
    )
    assert isinstance(answer, dict)
    return answer


def _record(
    adepthood: FakeAdepthood, habit_id: str = "adepthood-12", **changes: Any
) -> dict[str, Any]:
    event = {
        "habit_id": habit_id,
        "kind": "completion",
        "occurred_at": "2026-12-20T04:15:00Z",
        "idempotency_key": "card-1",
    }
    answer = _call(_habits(adepthood), "habit_event_record", **event | changes)
    assert isinstance(answer, dict)
    return answer


def _shape(value: Any) -> Any:
    """Return the keys of an answer, all the way down."""
    if isinstance(value, dict):
        return {key: _shape(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [_shape(inner) for inner in value]
    return None


def _holds(answer: Any, usual: Any, path: str = "") -> None:
    """Check that every usual key is there. More may stand beside them."""
    if isinstance(usual, dict):
        assert isinstance(answer, dict), path
        missing = usual.keys() - answer.keys()
        assert not missing, f"{path} lacks {missing}"
        for key, inner in usual.items():
            _holds(answer[key], inner, f"{path}.{key}")
    if isinstance(usual, list):
        assert isinstance(answer, list), path
        assert len(answer) == len(usual), path
        for one, other in zip(answer, usual, strict=True):
            _holds(one, other, f"{path}[]")


def test_every_answer_has_the_usual_shape_and_more_beside_it() -> None:
    """Ask both kinds of list the same things, and compare the keys."""
    own = HabitService(InMemoryHabitRepository(), clock=lambda: NOW)
    own_id = own.create_habit(
        owner_id=OWNER,
        name="Sit",
        start_date=date(2026, 1, 1),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    ).id
    adepthood = FakeAdepthood()
    linked, linked_id = _habits(adepthood), adepthood.add(12, "Sit")

    for tool, arguments in (
        (
            "habit_event_record",
            {
                "kind": "partial",
                "quantity": 2,
                "unit": "minutes",
                "occurred_at": "2026-12-20T04:15:00Z",
                "idempotency_key": "one",
            },
        ),
        ("habit_get", {}),
        ("habit_events_list", {}),
        ("habit_list", None),
        ("habits_today", {"timezone": PACIFIC}),
        ("habit_show_dashboard", {"timezone": PACIFIC}),
        ("habit_show_history", None),
        ("reminders_due", None),
    ):
        needs_id = tool.startswith("habit_") and arguments is not None
        needs_id = needs_id and tool != "habit_show_dashboard"
        answers = [
            _call(
                service,
                tool,
                **(arguments or {}),
                **({"habit_id": habit_id} if needs_id else {}),
            )
            for service, habit_id in ((linked, linked_id), (own, own_id))
        ]
        _holds(answers[0], _shape(answers[1]), tool)
    assert _call(linked, "reminders_due")["dispatches"] == []


def test_a_habit_keeps_its_facts_and_adds_adepthoods() -> None:
    adepthood = FakeAdepthood()
    low, clear = goal(5.0, "low"), goal(10.0, days_of_week=["Mon", "Sat"])
    habit_id = adepthood.add(12, "Sit", low, clear, stage="purple", is_carryover=True)

    habit = _call(_habits(adepthood), "habit_get", habit_id=habit_id)

    assert habit == {
        "id": "adepthood-12",
        "owner_id": OWNER,
        "name": "Sit",
        "start_date": "2026-01-01",
        "cadence": {
            "target": 10.0,
            "target_unit": "minutes",
            "frequency_unit": "per_day",
            "days_of_week": ["Mon", "Sat"],
            "frequency": 1.0,
        },
        "intention": None,
        "end_date": None,
        "review_date": None,
        "smallest_completion_unit": 1.0,
        "state": "active",
        "paused_at": None,
        "archived_at": None,
        "integration_metadata": {},
        "version": 0,
        "stage": "purple",
        "is_carryover": True,
        "streak": 3,
        "goals": [low, clear],
    }
    assert _call(_habits(adepthood), "habit_list") == [habit]


@pytest.mark.parametrize(
    ("goals", "target", "unit"),
    [
        ([goal(5.0, "low"), goal(20.0, "stretch"), goal(10.0)], 10.0, "minutes"),
        ([goal(5.0, "low"), goal(20.0, "stretch")], 5.0, "minutes"),
        ([goal(3.0, target_unit=" ", frequency_unit="per_month")], 3.0, "times"),
    ],
)
def test_the_clear_goal_or_else_the_first_speaks_for_the_schedule(
    goals: list[dict[str, Any]], target: float, unit: str
) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit", *goals)

    (habit,) = _call(_habits(adepthood), "habit_list")

    assert habit["cadence"]["target"] == target
    assert habit["cadence"]["target_unit"] == unit
    assert habit["cadence"]["frequency_unit"] == goals[-1]["frequency_unit"]


def test_a_habit_without_goals_can_still_be_listed_and_done() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit", goals=[])

    (habit,) = _call(_habits(adepthood), "habit_list")

    assert habit["cadence"]["target_unit"] == "times"
    assert _record(adepthood)["status"] == "done"


@pytest.mark.parametrize(
    ("goals", "units", "status", "due", "kinds"),
    [
        ([goal(5.0, "low"), goal(10.0)], 0.0, "open", True, []),
        ([goal(5.0, "low"), goal(10.0)], 3.0, "partly", True, ["partial"]),
        ([goal(5.0, "low"), goal(10.0)], 5.0, "done", True, ["completion"]),
        ([goal(10.0, days_of_week=["Mon"])], 0.0, "not_due", False, []),
        ([goal(10.0, is_additive=False)], 0.0, "limit", False, []),
        ([goal(10.0, is_additive=False)], 4.0, "limit", False, []),
    ],
)
def test_adepthoods_status_decides_what_is_due_and_done(
    goals: list[dict[str, Any]],
    units: float,
    status: str,
    due: bool,
    kinds: list[str],
) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit", *goals)
    if units:
        adepthood.log(12, units)

    (item,) = _today(adepthood)["habits"]

    assert item["status"] == status
    assert item["rule"] == f"adepthood_{status}"
    assert item["due"] is due
    assert [event["kind"] for event in item["observations"]] == kinds
    assert item["day_units"] == units
    for event in item["observations"]:
        assert (event["quantity"], event["unit"]) == (units, "minutes")
        assert event["local_day"] == "2026-12-19"
        # Midday in Los Angeles: Adepthood keeps the day, not the time.
        assert event["occurred_at"] == "2026-12-19T20:00:00Z"


def test_a_weekly_habit_stops_being_due_once_its_week_is_met() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Walk", WEEKLY)
    assert _today(adepthood)["habits"][0]["due"] is True

    adepthood.log(12, 2.0, date(2026, 12, 16))

    assert _today(adepthood)["habits"][0]["due"] is False


@pytest.mark.parametrize("zone", ["UTC", "Asia/Tokyo", "Mars/Olympus"])
def test_today_is_the_accounts_own_day_whatever_zone_is_passed(zone: str) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    answer = _today(adepthood, timezone=zone)

    assert answer["local_date"] == "2026-12-19"
    assert answer["timezone"] == PACIFIC
    assert _call(_habits(adepthood), "habit_show_dashboard", timezone=zone) == (
        _call(_habits(adepthood), "habit_show_dashboard")
    )


def test_an_earlier_day_can_be_asked_for_and_a_later_one_is_refused() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")
    adepthood.log(12, 10.0, date(2026, 12, 18))

    answer = _today(adepthood, local_date="2026-12-18")
    assert answer["local_date"] == "2026-12-18"
    assert answer["habits"][0]["status"] == "done"
    with pytest.raises(ToolError, match=r": completion_date_in_future$"):
        _today(adepthood, local_date="2026-12-20")


def test_a_check_off_is_adepthoods_and_reads_back_as_done() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    answer = _record(adepthood)

    assert answer == {
        "id": "adepthood-12-2026-12-19",
        "owner_id": OWNER,
        "habit_id": "adepthood-12",
        "kind": "completion",
        "occurred_at": "2026-12-20T04:15:00Z",
        "created_at": "2026-12-20T04:30:00Z",
        "quantity": None,
        "unit": None,
        "note": None,
        "version": 0,
        "replayed": False,
        "local_day": "2026-12-19",
        "status": "done",
        "streak": 4,
        "day_units": 10.0,
        "reason_code": "streak_incremented",
    }
    ((path, headers, body),) = adepthood.posts
    assert path == "/agents/habits/12/completions"
    assert headers["idempotency-key"] == "card-1"
    assert body == {"occurred_at": "2026-12-20T04:15:00+00:00"}
    (item,) = _today(adepthood)["habits"]
    assert [event["kind"] for event in item["observations"]] == ["completion"]


@pytest.mark.parametrize(
    ("event", "kind", "status"),
    [
        ({"kind": "partial", "quantity": 2}, "partial", "partly"),
        ({"kind": "completion", "quantity": 2}, "partial", "partly"),
        ({"kind": "partial", "quantity": 12}, "completion", "done"),
        ({"kind": "partial", "quantity": 2, "unit": "Minute"}, "partial", "partly"),
        ({"kind": "partial", "quantity": 2, "unit": " "}, "partial", "partly"),
    ],
)
def test_an_amount_is_sent_and_the_answer_says_what_the_day_came_to(
    event: dict[str, Any], kind: str, status: str
) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    answer = _record(adepthood, **event)

    ((_, _, body),) = adepthood.posts
    assert body["completed_units"] == event["quantity"]
    assert (answer["kind"], answer["status"]) == (kind, status)
    assert (answer["quantity"], answer["unit"]) == (event["quantity"], "minutes")


@pytest.mark.parametrize(
    ("event", "refusal"),
    [
        ({"kind": "miss"}, MANAGED),
        ({"kind": "skip"}, MANAGED),
        ({"kind": "intentional_rest"}, MANAGED),
        ({"note": "a private note"}, MANAGED),
        ({"kind": "partial"}, AMOUNT_REQUIRED),
        ({"quantity": 2, "unit": "miles"}, UNIT_MISMATCH),
        ({"quantity": 0}, "event_quantity_invalid"),
        ({"quantity": "inf"}, "event_quantity_invalid"),
        ({"unit": "minutes"}, "event_measurement_invalid"),
        ({"occurred_at": "2026-12-20T04:15:00"}, "event_timestamp_invalid"),
        ({"idempotency_key": " "}, "event_idempotency_key_invalid"),
        ({"idempotency_key": "caf\u00e9"}, "event_idempotency_key_invalid"),
        ({"idempotency_key": "a\r\nX: 1"}, "event_idempotency_key_invalid"),
        ({"idempotency_key": "k" * 201}, "event_idempotency_key_invalid"),
        ({"habit_id": "adepthood-99", "quantity": 2}, "habit_not_found"),
        ({"habit_id": "12"}, "habit_not_found"),
        ({"habit_id": "adepthood-012"}, "habit_not_found"),
        ({"habit_id": "adepthood-12/../13"}, "habit_not_found"),
        ({"habit_id": "3f0c0c36-7a52-4d0e-9d6e-1f1f7d0c2b11"}, "habit_not_found"),
    ],
)
def test_what_cannot_be_kept_is_refused_and_never_sent(
    event: dict[str, Any], refusal: str
) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    with pytest.raises(ToolError, match=re.escape(f": {refusal}") + "$") as error:
        _record(adepthood, **event)

    assert "private" not in str(error.value)
    assert not adepthood.posts


def test_a_blank_note_is_no_note() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    assert _record(adepthood, note=" ")["note"] is None


def test_adepthoods_own_refusals_come_back_as_codes() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")
    adepthood.add(13, "Coffee", goal(2.0, is_additive=False))

    for habit_id, code in (
        ("adepthood-99", "habit_not_found"),
        ("adepthood-13", "amount_required"),
    ):
        with pytest.raises(ToolError, match=f": {code}$"):
            _record(adepthood, habit_id)


def test_the_logged_days_are_listed_oldest_first() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")
    adepthood.add(13, "Walk")
    adepthood.log(13, 10.0)
    for back, units in ((0, 10.0), (3, 2.0), (364, 10.0), (365, 10.0)):
        adepthood.log(12, units, adepthood.today - timedelta(days=back))

    events = _call(_habits(adepthood), "habit_events_list", habit_id="adepthood-12")

    assert [
        (event["local_day"], event["kind"], event["quantity"]) for event in events
    ] == [
        ("2025-12-20", "completion", 10.0),
        ("2026-12-16", "partial", 2.0),
        ("2026-12-19", "completion", 10.0),
    ]
    assert events[0]["occurred_at"] == "2025-12-20T20:00:00Z"
    assert {event["unit"] for event in events} == {"minutes"}
    with pytest.raises(ToolError, match=r": habit_not_found$"):
        _call(_habits(adepthood), "habit_events_list", habit_id="adepthood-99")


def test_an_amount_under_a_limit_is_never_called_a_completion() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Coffee", goal(2.0, is_additive=False, target_unit="cups"))
    adepthood.log(12, 3.0)

    answer = _record(adepthood, kind="partial", quantity=1, unit="cup")
    (event,) = _call(_habits(adepthood), "habit_events_list", habit_id="adepthood-12")

    assert (answer["kind"], answer["status"]) == ("partial", "limit")
    assert (event["kind"], event["quantity"]) == ("partial", 4.0)


def test_a_record_for_today_never_claims_an_hour_still_to_come() -> None:
    morning = datetime(2026, 12, 19, 16, 5, tzinfo=UTC)
    adepthood = FakeAdepthood(now=morning)
    adepthood.add(12, "Sit")
    adepthood.log(12, 10.0)

    (item,) = _today(adepthood)["habits"]

    assert item["observations"][0]["occurred_at"] == "2026-12-19T16:05:00Z"


@pytest.mark.parametrize(
    ("moment", "day"),
    [
        # Two minutes on either side of midnight in the winter.
        ("2026-12-18T23:58:00-08:00", "2026-12-18"),
        ("2026-12-19T00:02:00-08:00", "2026-12-19"),
        # The card and other callers write the same moments their own way.
        ("2026-12-19T07:58:00Z", "2026-12-18"),
        ("2026-12-19T08:02:00Z", "2026-12-19"),
        ("2026-12-19T17:02:00+09:00", "2026-12-19"),
    ],
)
def test_the_day_is_the_moment_in_the_accounts_zone(moment: str, day: str) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    answer = _record(adepthood, occurred_at=moment)

    assert answer["local_day"] == day
    assert adepthood.units[12] == {date.fromisoformat(day): 10.0}


@pytest.mark.parametrize(
    ("now", "moment", "day"),
    [
        # Clocks go forward on March 8, 2026, and back on November 1.
        ("2026-03-08T20:00:00Z", "2026-03-08T07:58:00Z", "2026-03-07"),
        ("2026-03-08T20:00:00Z", "2026-03-08T08:02:00Z", "2026-03-08"),
        ("2026-03-09T20:00:00Z", "2026-03-09T06:58:00Z", "2026-03-08"),
        ("2026-03-09T20:00:00Z", "2026-03-09T07:02:00Z", "2026-03-09"),
        ("2026-11-01T20:00:00Z", "2026-11-01T06:58:00Z", "2026-10-31"),
        ("2026-11-01T20:00:00Z", "2026-11-01T07:02:00Z", "2026-11-01"),
        ("2026-11-02T20:00:00Z", "2026-11-02T07:58:00Z", "2026-11-01"),
        ("2026-11-02T20:00:00Z", "2026-11-02T08:02:00Z", "2026-11-02"),
    ],
)
def test_the_day_holds_where_the_clocks_change(now: str, moment: str, day: str) -> None:
    adepthood = FakeAdepthood(now=datetime.fromisoformat(now))
    adepthood.add(12, "Sit")

    assert _record(adepthood, occurred_at=moment)["local_day"] == day
    (event,) = _call(_habits(adepthood), "habit_events_list", habit_id="adepthood-12")
    stood_for = datetime.fromisoformat(event["occurred_at"])
    assert event["local_day"] == day
    assert stood_for.astimezone(adepthood.zone).date().isoformat() == day


def test_the_window_is_adepthoods_and_its_refusal_is_passed_on() -> None:
    """A caller ahead of the account can name a day it hasn't reached yet."""
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    edge = _record(adepthood, occurred_at="2026-12-12T00:00:00-08:00")
    assert edge["local_day"] == "2026-12-12"
    for moment, code in (
        ("2026-12-20T17:00:00+09:00", "completion_date_in_future"),
        ("2026-12-11T23:59:00-08:00", "completion_date_too_old"),
    ):
        with pytest.raises(ToolError, match=f": {code}$"):
            _record(adepthood, occurred_at=moment, idempotency_key=code)
    assert list(adepthood.units[12]) == [date(2026, 12, 12)]


@pytest.mark.parametrize("quantity", [None, 2.0])
def test_a_retry_after_a_lost_answer_is_the_same_request_and_counts_once(
    quantity: float | None,
) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")
    adepthood.answers = [httpx2.ReadTimeout("lost")]
    if quantity is not None:
        # The amount's unit is looked up first, and that answer arrives.
        found = _look_up(adepthood)
        adepthood.answers.insert(0, found)

    with pytest.raises(ToolError, match="adepthood_unavailable"):
        _record(adepthood, quantity=quantity)
    answer = _record(adepthood, quantity=quantity)

    first, second = adepthood.posts
    assert (first[0], first[2]) == (second[0], second[2])
    assert first[1]["idempotency-key"] == second[1]["idempotency-key"] == "card-1"
    assert adepthood.units[12] == {date(2026, 12, 19): quantity or 10.0}
    assert answer["day_units"] == (quantity or 10.0)


def _look_up(adepthood: FakeAdepthood) -> httpx2.Response:
    headers = {"Authorization": "Bearer header.claims.signature"}
    _, body = adepthood.handle("GET", "/agents/habits/today", headers, b"")
    return httpx2.Response(200, json=body)


def test_a_habit_checked_off_in_the_app_meanwhile_is_not_logged_twice() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")
    adepthood.log(12, 5.0)

    answer = _record(adepthood)

    assert answer["day_units"] == 5.0


def test_a_check_off_finishes_what_was_partly_logged_or_undone() -> None:
    """Whatever the day held short of the goal, "done" ends it at the goal."""
    for logged in (3.0, 0.0):
        adepthood = FakeAdepthood()
        adepthood.add(12, "Sit")
        adepthood.log(12, logged)

        answer = _record(adepthood)

        assert answer["kind"] == "completion"
        assert (answer["status"], answer["day_units"]) == ("done", 10.0)


def test_an_amount_short_of_the_goal_is_never_called_a_completion() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit")

    answer = _record(adepthood, quantity=2.0)

    assert (answer["kind"], answer["status"]) == ("partial", "partly")


def test_the_card_draws_an_adepthood_list() -> None:
    """Open ones lead, a limit never shows, and long names are cut as usual."""
    adepthood = FakeAdepthood()
    adepthood.add(1, "Alphabetize the spice drawer again")
    adepthood.add(2, "Coffee", goal(2.0, is_additive=False))
    adepthood.add(3, "Sit")
    adepthood.add(4, "Walk")
    adepthood.add(5, "Laundry", goal(1.0, days_of_week=["Mon"]))
    adepthood.log(3, 10.0)
    adepthood.log(4, 1.0)

    evaluation = _habits(adepthood).today(owner_id=OWNER, timezone="UTC")

    data = dashboard(evaluation)
    assert data["main"] == {"value": "1 of 3", "label": "done today"}
    assert [(item["label"], item["value"]) for item in data["bubbles"]] == [
        ("Alphabetize the spice…", "Open"),
        ("Walk", "Partly"),
        ("Sit", "Done"),
    ]
    assert data["action"]["label"] == "Check one off"
    assert summary(evaluation).startswith(
        "1 of 3 done today (Dec 19). Open: Alphabetize the spice…, Walk. "
    )


@pytest.mark.parametrize("logged", [0, 10])
def test_the_card_with_over_twenty_habits_and_with_all_of_them_done(
    logged: int,
) -> None:
    adepthood = FakeAdepthood()
    for number in range(1, 25):
        adepthood.add(number, f"Habit {number}")
        if logged:
            adepthood.log(number, logged)

    data = dashboard(_habits(adepthood).today(owner_id=OWNER, timezone="UTC"))

    assert data["main"]["value"] == f"{24 if logged else 0} of 24"
    assert (data["line"] == "All done for today") is bool(logged)


def test_the_card_with_nothing_due() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(2, "Coffee", goal(2.0, is_additive=False))

    data = dashboard(_habits(adepthood).today(owner_id=OWNER, timezone="UTC"))

    assert data["empty"] is True
    assert data["line"] == "Nothing due today"


def test_history_is_a_year_of_days_as_adepthood_stored_them() -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, "Sit\n twice")
    adepthood.add(13, "Coffee", goal(2.0, is_additive=False))
    adepthood.add(14, "Walk")
    adepthood.log(13, 3.0)
    adepthood.log(14, 1.0)
    for back in (0, 9, 364, 365):
        adepthood.log(12, 10.0, adepthood.today - timedelta(days=back))

    data = history(_habits(adepthood), OWNER, NOW)

    assert data["kind"] == "days"
    assert data["series"] == [
        {
            "id": "habit-1",
            "name": "Sit twice",
            "glyph": "shoe",
            "done": ["2025-12-20", "2026-12-10", "2026-12-19"],
        },
        {"id": "habit-2", "name": "Walk", "glyph": "mat", "done": []},
    ]


def test_the_page_draws_a_plain_date_on_that_day_in_every_zone() -> None:
    """The page turns a moment into the viewer's day, but takes a plain date as is."""
    page = page_html()
    start = page.index("function dayOf(value)")
    day_of = page[start : page.index("\n}", start)]
    (pattern,) = re.findall(r"const plain = /(.+)/\.exec\(value\);", day_of)

    assert re.fullmatch(pattern.strip("^$"), "2026-12-19")
    assert "if (plain) return Date.UTC(plain[1], plain[2] - 1, plain[3]);" in day_of
    assert "(Array.isArray(s.done) ? s.done : []).map(dayOf)" in page


def test_what_is_not_written_out_is_refused_rather_than_kept_elsewhere() -> None:
    """A method added to the service later must not reach for another list."""
    adepthood = FakeAdepthood()
    habit_id = adepthood.add(12, "Sit")
    habits = _habits(adepthood)

    for ask in (
        lambda: habits.export_owner_data(owner_id=OWNER),
        lambda: habits.erase_owner_data(owner_id=OWNER),
        lambda: habits.list_reminders(owner_id=OWNER, habit_id=habit_id),
        lambda: habits.create_habit(
            owner_id=OWNER,
            name="Read",
            start_date=date(2026, 12, 19),
            cadence=Cadence.daily(target=1, target_unit="page"),
        ),
    ):
        with pytest.raises(HabitGoblinError, match=r"^managed_in_adepthood: "):
            ask()
