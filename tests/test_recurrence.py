"""Deterministic fixtures for timezone-aware Habit due evaluation."""

from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from habit_goblin.domain import Cadence, DueRule, EventKind, HabitPatch, Transition
from habit_goblin.errors import ValidationError
from habit_goblin.repository import InMemoryHabitRepository, SqliteHabitRepository
from habit_goblin.service import HabitService


def _service(now: datetime) -> HabitService:
    return HabitService(InMemoryHabitRepository(), clock=lambda: now)


def _daily(service: HabitService, *, owner_id: str = "owner-a") -> str:
    return service.create_habit(
        owner_id=owner_id,
        name="Walk",
        start_date=date(2026, 1, 1),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    ).id


def test_same_instant_derives_different_dates_by_iana_timezone() -> None:
    now = datetime(2026, 12, 11, 4, 30, tzinfo=UTC)
    service = _service(now)
    _daily(service)

    pacific = service.today(owner_id="owner-a", timezone="America/Los_Angeles")
    tokyo = service.today(owner_id="owner-a", timezone="Asia/Tokyo")

    assert pacific.local_date == date(2026, 12, 10)
    assert tokyo.local_date == date(2026, 12, 11)
    assert pacific.habits[0].rule is DueRule.DAILY
    assert pacific.habits[0].explanation == (
        "daily cadence is due on an active in-bound local date"
    )


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 3, 8, 9, 30, tzinfo=UTC),
        datetime(2026, 3, 8, 10, 30, tzinfo=UTC),
        datetime(2026, 11, 1, 8, 30, tzinfo=UTC),
        datetime(2026, 11, 1, 9, 30, tzinfo=UTC),
    ],
)
def test_dst_transition_instants_keep_the_correct_local_date(now: datetime) -> None:
    service = _service(now)
    _daily(service)

    result = service.today(owner_id="owner-a", timezone="America/Los_Angeles")

    assert result.local_date == now.astimezone(ZoneInfo("America/Los_Angeles")).date()
    assert result.habits[0].due


def test_weekly_and_date_boundaries_have_stable_rules() -> None:
    service = _service(datetime(2026, 12, 11, 20, tzinfo=UTC))
    habit = service.create_habit(
        owner_id="owner-a",
        name="Strength",
        start_date=date(2026, 12, 10),
        cadence=Cadence.weekly(
            target=1,
            target_unit="session",
            days_of_week=("Fri",),
        ),
    )
    service.patch_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        patch=HabitPatch(end_date=date(2026, 12, 12)),
        today=date(2026, 12, 9),
    )

    before = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 9)
    )
    friday = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 11)
    )
    saturday = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 12)
    )
    after = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 13)
    )

    assert before.habits[0].rule is DueRule.BEFORE_START
    assert friday.habits[0].rule is DueRule.WEEKLY_WEEKDAY
    assert friday.habits[0].due
    assert saturday.habits[0].rule is DueRule.WEEKLY_OFF_DAY
    assert after.habits[0].rule is DueRule.AFTER_END


def test_weekly_evaluation_is_independent_of_locale_formatting() -> None:
    class LocalizedDate(date):
        def strftime(self, date_format: str) -> str:
            return "ven."

    service = _service(datetime(2026, 12, 11, 20, tzinfo=UTC))
    service.create_habit(
        owner_id="owner-a",
        name="Strength",
        start_date=date(2026, 12, 1),
        cadence=Cadence.weekly(
            target=1,
            target_unit="session",
            days_of_week=("Fri",),
        ),
    )

    result = service.today(
        owner_id="owner-a",
        timezone="UTC",
        local_date=LocalizedDate(2026, 12, 11),
    )

    assert result.habits[0].rule is DueRule.WEEKLY_WEEKDAY


def test_effective_cadence_preserves_each_dates_meaning() -> None:
    service = _service(datetime(2026, 12, 12, 20, tzinfo=UTC))
    habit_id = _daily(service)
    revised = Cadence.weekly(
        target=1,
        target_unit="session",
        days_of_week=("Sat",),
    )
    service.patch_habit(
        owner_id="owner-a",
        habit_id=habit_id,
        patch=HabitPatch(
            cadence=revised,
            cadence_effective_on=date(2026, 12, 12),
        ),
        today=date(2026, 12, 10),
    )

    prior = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 11)
    )
    effective = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 12)
    )

    assert prior.habits[0].rule is DueRule.DAILY
    assert prior.habits[0].cadence.frequency_unit == "per_day"
    assert effective.habits[0].rule is DueRule.WEEKLY_WEEKDAY
    assert effective.habits[0].cadence == revised


def test_pause_resume_and_archive_are_evaluated_historically() -> None:
    service = _service(datetime(2026, 12, 14, 20, tzinfo=UTC))
    habit_id = _daily(service)
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit_id,
        transition=Transition.PAUSE,
        now=datetime(2026, 12, 10, 18, tzinfo=UTC),
    )
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit_id,
        transition=Transition.RESUME,
        now=datetime(2026, 12, 12, 18, tzinfo=UTC),
    )
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit_id,
        transition=Transition.ARCHIVE,
        now=datetime(2026, 12, 13, 18, tzinfo=UTC),
    )

    paused = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 11)
    )
    resumed = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 12)
    )
    archived = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 13)
    )

    assert paused.habits[0].rule is DueRule.PAUSED
    assert not paused.habits[0].due
    assert resumed.habits[0].rule is DueRule.DAILY
    assert archived.habits[0].rule is DueRule.ARCHIVED


def test_backfilled_observations_stay_on_their_effective_local_date() -> None:
    service = _service(datetime(2026, 12, 12, 20, tzinfo=UTC))
    habit_id = _daily(service)
    occurred_at = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)
    event = service.create_event(
        owner_id="owner-a",
        habit_id=habit_id,
        kind=EventKind.PARTIAL,
        occurred_at=occurred_at,
        created_at=datetime(2026, 12, 12, 20, tzinfo=UTC),
        quantity=5,
        unit="minutes",
        idempotency_key="backfill-partial",
    )

    pacific = service.today(
        owner_id="owner-a",
        timezone="America/Los_Angeles",
        local_date=date(2026, 12, 10),
    )
    tokyo = service.today(
        owner_id="owner-a",
        timezone="Asia/Tokyo",
        local_date=date(2026, 12, 11),
    )

    assert pacific.habits[0].observations == (event,)
    assert tokyo.habits[0].observations == (event,)


def test_every_explicit_observation_kind_is_returned_without_fabricated_misses() -> (
    None
):
    service = _service(datetime(2026, 12, 12, 20, tzinfo=UTC))
    habit_id = _daily(service)
    kinds = (
        EventKind.COMPLETION,
        EventKind.PARTIAL,
        EventKind.INTENTIONAL_REST,
        EventKind.SKIP,
        EventKind.MISS,
    )
    for index, kind in enumerate(kinds):
        service.create_event(
            owner_id="owner-a",
            habit_id=habit_id,
            kind=kind,
            occurred_at=datetime(2026, 12, 11, 8, index, tzinfo=UTC),
            created_at=datetime(2026, 12, 12, 20, tzinfo=UTC),
            idempotency_key=f"observation-{kind.value}",
        )

    observed = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 11)
    )
    absent = service.today(
        owner_id="owner-a", timezone="UTC", local_date=date(2026, 12, 10)
    )

    assert tuple(event.kind for event in observed.habits[0].observations) == kinds
    assert not absent.habits[0].observations


def test_today_is_owner_scoped_and_rejects_invalid_calendar_context() -> None:
    now = datetime(2026, 12, 11, 20, tzinfo=UTC)
    service = _service(now)
    _daily(service, owner_id="owner-a")
    _daily(service, owner_id="owner-b")

    result = service.today(owner_id="owner-a", timezone="UTC")

    assert len(result.habits) == 1
    assert result.habits[0].habit.owner_id == "owner-a"
    with pytest.raises(ValidationError, match="timezone_invalid"):
        service.today(owner_id="owner-a", timezone="UTC+02:00")
    with pytest.raises(ValidationError, match="timezone_invalid"):
        service.today(owner_id="owner-a", timezone="localtime")


def test_today_rejects_a_naive_injected_clock() -> None:
    service = _service(datetime(2026, 12, 11, 20))

    with pytest.raises(ValidationError, match="evaluation_clock_invalid"):
        service.today(owner_id="owner-a", timezone="UTC")


def test_sqlite_today_is_owner_scoped_after_restart(tmp_path: Path) -> None:
    database = tmp_path / "habits.sqlite3"
    now = datetime(2026, 12, 11, 20, tzinfo=UTC)
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository, clock=lambda: now)
        _daily(service, owner_id="owner-a")
        _daily(service, owner_id="owner-b")

    with SqliteHabitRepository(database) as reopened:
        result = HabitService(reopened, clock=lambda: now).today(
            owner_id="owner-a",
            timezone="UTC",
        )

    assert len(result.habits) == 1
    assert result.habits[0].habit.owner_id == "owner-a"
