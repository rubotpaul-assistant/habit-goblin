"""An Adepthood account's habits, answered in Habit Goblin's own shapes.

Adepthood decides what is due, what is done and which day it is. This only says it
the way the tools and the card already do. What Adepthood knows beyond that, such as
the streak, is added beside the usual fields and never replaces one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, NoReturn, cast

from habit_goblin.domain import (
    Cadence,
    CompletionHistory,
    DueRule,
    EventKind,
    Habit,
    HabitDueEvaluation,
    HabitEvent,
    ReminderDispatchEvaluation,
    TodayEvaluation,
)
from habit_goblin.errors import (
    ErrorCode,
    HabitGoblinError,
    NotFoundError,
    ValidationError,
)
from habit_goblin.service import HabitService

if TYPE_CHECKING:
    from collections.abc import Callable
    from zoneinfo import ZoneInfo

    from habit_goblin.adepthood import (
        AdepthoodClient,
        Goal,
        HabitDay,
        LoggedDay,
        Receipt,
        Today,
    )
    from habit_goblin.repository import HabitRepository

MANAGED = (
    f"{ErrorCode.MANAGED_IN_ADEPTHOOD}: This person's habits are in their Adepthood "
    "account, and this is done in the Adepthood app. Nothing was changed. Here they "
    "can be read, checked off, or logged with an amount."
)
UNIT_MISMATCH = (
    f"{ErrorCode.EVENT_UNIT_MISMATCH}: Give the amount in the unit of this habit's "
    "goal, which habit_get shows as cadence.target_unit. Nothing was recorded."
)
AMOUNT_REQUIRED = (
    f"{ErrorCode.EVENT_AMOUNT_REQUIRED}: Give the amount as quantity. "
    "Nothing was recorded."
)
_PREFIX = "adepthood-"
_ID = re.compile(_PREFIX + r"([1-9][0-9]{0,17})")
# An idempotency key travels as an HTTP header, which carries printable ASCII.
_HEADER_SAFE_KEY = re.compile(r"[\x20-\x7e]{1,200}")
_NO_UNIT = "times"
_MIDDAY = time(12)
_YEAR = timedelta(days=364)  # The last 365 days, today included.
_RULES = {
    "done": (DueRule.ADEPTHOOD_DONE, "Adepthood counts this day as done"),
    "partly": (DueRule.ADEPTHOOD_PARTLY, "some is logged, short of the lowest goal"),
    "open": (DueRule.ADEPTHOOD_OPEN, "due on this day, with nothing logged yet"),
    "not_due": (
        DueRule.ADEPTHOOD_NOT_DUE,
        "not scheduled on this day, or the week or month is already met",
    ),
    "limit": (
        DueRule.ADEPTHOOD_LIMIT,
        "a limit to stay under, so there is nothing to check off",
    ),
}
_KINDS = {"done": EventKind.COMPLETION, "partly": EventKind.PARTIAL}


class ManagedInAdepthoodError(HabitGoblinError):
    """Something only the Adepthood app does for this person's habits."""

    def __init__(self) -> None:
        super().__init__(MANAGED)


class _NoOwnList:
    """Stands where the person's own list would be, and refuses every use of it."""

    def __getattr__(self, name: str) -> NoReturn:
        raise ManagedInAdepthoodError


@dataclass(frozen=True, slots=True)
class AdepthoodCadence(Cadence):
    """The schedule of the goal that speaks for a habit, as Adepthood keeps it."""

    frequency: float = 1.0

    def __post_init__(self) -> None:
        """Accept what Adepthood already accepted, such as three times a month."""


@dataclass(slots=True)
class AdepthoodHabit(Habit):
    """A habit with what Adepthood knows about it besides."""

    stage: str | int | None = None
    is_carryover: bool = False
    streak: int = 0
    goals: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class AdepthoodEvent(HabitEvent):
    """What is logged for one local day. Adepthood keeps the day, not the time."""

    local_day: date | None = None


@dataclass(frozen=True, slots=True)
class AdepthoodRecordedEvent(AdepthoodEvent):
    """A new record, and what it made of the day."""

    status: str = ""
    streak: int = 0
    day_units: float = 0.0
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class AdepthoodDueEvaluation(HabitDueEvaluation):
    """A habit's day, with the status Adepthood gave it."""

    status: str = ""
    day_units: float = 0.0
    period_units: float = 0.0


class AdepthoodHabits(HabitService):
    """Answer for a person whose habits Adepthood keeps.

    What isn't written out here would reach for their own list, and is refused.
    """

    def __init__(
        self,
        client: AdepthoodClient,
        zone: ZoneInfo,
        clock: Callable[[], datetime],
    ) -> None:
        super().__init__(cast("HabitRepository", _NoOwnList()), clock=clock)
        self._client = client
        self._zone = zone
        self._clock = clock

    def default_timezone(self, *, owner_id: str) -> str:
        """Return the account's own zone."""
        return self._zone.key

    def today(
        self, *, owner_id: str, timezone: str, local_date: date | None = None
    ) -> TodayEvaluation:
        """Say what Adepthood shows on its own today, or on an earlier day.

        The day belongs to the account, so the caller's zone doesn't change it. The
        answer names the zone that was used.
        """
        now = self._clock().astimezone(UTC)
        shown = self._client.today(local_date)
        return TodayEvaluation(
            evaluated_at=now,
            local_date=shown.local_date,
            timezone=shown.timezone.key,
            habits=tuple(
                _evaluation(_habit(item, owner_id), item, shown, now)
                for item in shown.habits
            ),
        )

    def list_habits(self, *, owner_id: str) -> list[Habit]:
        """List the habits the Adepthood app shows, in its order."""
        return [_habit(item, owner_id) for item in self._client.today().habits]

    def get_habit(self, *, owner_id: str, habit_id: str) -> Habit:
        """Return one of those habits."""
        _number(habit_id)
        for habit in self.list_habits(owner_id=owner_id):
            if habit.id == habit_id:
                return habit
        raise NotFoundError(ErrorCode.HABIT_NOT_FOUND)

    def list_events(self, *, owner_id: str, habit_id: str) -> list[HabitEvent]:
        """Return the last 365 days with something logged, oldest first."""
        habit = self.get_habit(owner_id=owner_id, habit_id=habit_id)
        first, last = self._year(self._clock())
        answer = self._client.days(first, last, _number(habit_id))
        return [
            self._logged(habit, day, counts=not item.is_limit)
            for item in answer.habits
            if _id(item.habit_id) == habit_id
            for day in item.days
        ]

    def completion_history(
        self, *, owner_id: str, now: datetime
    ) -> list[CompletionHistory]:
        """Return the days each habit was done, on the days Adepthood stored.

        A habit with a limit is left out: a day under it leaves nothing to draw.
        """
        return [
            CompletionHistory(
                name=item.name,
                done=tuple(day.local_day for day in item.days if day.done),
            )
            for item in self._client.days(*self._year(now)).habits
            if not item.is_limit
        ]

    def create_event(
        self,
        *,
        owner_id: str,
        habit_id: str,
        kind: EventKind,
        occurred_at: datetime,
        created_at: datetime,
        quantity: float | None = None,
        unit: str | None = None,
        note: str | None = None,
        idempotency_key: str,
    ) -> HabitEvent:
        """Check a habit off for its day, or log an amount toward it."""
        if kind not in _KINDS.values() or (note is not None and note.strip()):
            raise ManagedInAdepthoodError
        if kind is EventKind.PARTIAL and quantity is None:
            raise ValidationError(AMOUNT_REQUIRED)
        number, key = _number(habit_id), _header_key(idempotency_key)
        if quantity is not None:
            unit = self._goal_unit(owner_id, habit_id, unit)
        # Building the event first refuses a bad time or amount before it is sent.
        event = HabitEvent(
            id=habit_id,
            owner_id=owner_id,
            habit_id=habit_id,
            kind=kind,
            occurred_at=occurred_at,
            created_at=created_at,
            quantity=quantity,
            unit=unit,
        )
        receipt = self._client.record(number, event.occurred_at, quantity, key)
        return _recorded(event, receipt)

    def reminders_due(self, *, owner_id: str) -> ReminderDispatchEvaluation:
        """Return none: Adepthood sends its own reminders."""
        return ReminderDispatchEvaluation(
            evaluated_at=self._clock().astimezone(UTC), dispatches=()
        )

    def _year(self, now: datetime) -> tuple[date, date]:
        today = now.astimezone(self._zone).date()
        return today - _YEAR, today

    def _goal_unit(self, owner_id: str, habit_id: str, given: str | None) -> str:
        """Return the habit's own unit, and refuse an amount given in another."""
        habit = self.get_habit(owner_id=owner_id, habit_id=habit_id)
        unit = habit.cadence.target_unit
        if given and given.strip() and _singular(given) != _singular(unit):
            raise ValidationError(UNIT_MISMATCH)
        return unit

    def _logged(self, habit: Habit, day: LoggedDay, *, counts: bool) -> AdepthoodEvent:
        done = counts and day.done
        return _day_event(
            habit,
            EventKind.COMPLETION if done else EventKind.PARTIAL,
            day.units,
            _moment(day.local_day, self._zone, self._clock().astimezone(UTC)),
            day.local_day,
        )


def _id(number: int) -> str:
    return f"{_PREFIX}{number}"


def _number(habit_id: str) -> int:
    """Read Adepthood's number back, and find nothing under any other id."""
    match = _ID.fullmatch(habit_id)
    if match is None:
        raise NotFoundError(ErrorCode.HABIT_NOT_FOUND)
    return int(match[1])


def _header_key(idempotency_key: str) -> str:
    key = idempotency_key.strip()
    if not _HEADER_SAFE_KEY.fullmatch(key):
        raise ValidationError(ErrorCode.EVENT_IDEMPOTENCY_KEY_INVALID)
    return key


def _singular(unit: str) -> str:
    return unit.strip().casefold().removesuffix("s")


def _habit(item: HabitDay, owner_id: str) -> AdepthoodHabit:
    return AdepthoodHabit(
        id=_id(item.habit_id),
        owner_id=owner_id,
        name=item.name,
        start_date=item.start_date,
        cadence=_cadence(item.goals),
        stage=item.stage,
        is_carryover=item.is_carryover,
        streak=item.streak,
        goals=tuple(goal.model_dump() for goal in item.goals),
    )


def _cadence(goals: tuple[Goal, ...]) -> AdepthoodCadence:
    """Let the clear goal speak for the habit, or else the first."""
    goal = next((goal for goal in goals if goal.tier == "clear"), None)
    goal = goal or next(iter(goals), None)
    if goal is None:
        return AdepthoodCadence(
            target=1.0, target_unit=_NO_UNIT, frequency_unit="per_day"
        )
    return AdepthoodCadence(
        target=goal.target,
        target_unit=goal.target_unit.strip() or _NO_UNIT,
        frequency_unit=goal.frequency_unit,
        days_of_week=goal.days_of_week or (),
        frequency=goal.frequency,
    )


def _evaluation(
    habit: AdepthoodHabit, item: HabitDay, shown: Today, now: datetime
) -> AdepthoodDueEvaluation:
    rule, explanation = _RULES[item.status]
    kind = _KINDS.get(item.status)
    moment = _moment(shown.local_date, shown.timezone, now)
    return AdepthoodDueEvaluation(
        habit=habit,
        cadence=habit.cadence,
        due=item.status in {"done", "partly", "open"},
        rule=rule,
        explanation=explanation,
        observations=(
            ()
            if kind is None
            else (_day_event(habit, kind, item.day_units, moment, shown.local_date),)
        ),
        status=item.status,
        day_units=item.day_units,
        period_units=item.period_units,
    )


def _day_event(
    habit: Habit, kind: EventKind, units: float, moment: datetime, local_day: date
) -> AdepthoodEvent:
    return AdepthoodEvent(
        id=f"{habit.id}-{local_day}",
        owner_id=habit.owner_id,
        habit_id=habit.id,
        kind=kind,
        occurred_at=moment,
        created_at=moment,
        quantity=units if units > 0 else None,
        unit=habit.cadence.target_unit if units > 0 else None,
        local_day=local_day,
    )


def _recorded(event: HabitEvent, receipt: Receipt) -> AdepthoodRecordedEvent:
    """Return the event as Adepthood took it: only a met goal is a completion."""
    return AdepthoodRecordedEvent(
        id=f"{event.habit_id}-{receipt.local_day}",
        owner_id=event.owner_id,
        habit_id=event.habit_id,
        kind=_KINDS.get(receipt.status, EventKind.PARTIAL),
        occurred_at=event.occurred_at,
        created_at=event.created_at,
        quantity=event.quantity,
        unit=event.unit,
        local_day=receipt.local_day,
        status=receipt.status,
        streak=receipt.streak,
        day_units=receipt.day_units,
        reason_code=receipt.reason_code,
    )


def _moment(day: date, zone: ZoneInfo, now: datetime) -> datetime:
    """Stand a moment for a whole day: its noon, or now while that is still to come."""
    return min(datetime.combine(day, _MIDDAY, tzinfo=zone).astimezone(UTC), now)
