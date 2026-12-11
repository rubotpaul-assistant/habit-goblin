"""Deterministic timezone-aware Habit recurrence evaluation."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from habit_goblin.domain import (
    WEEKDAYS,
    Cadence,
    CadenceRevision,
    DueRule,
    Habit,
    HabitDueEvaluation,
    HabitState,
    LifecycleEvent,
    TodayEvaluation,
    Transition,
)
from habit_goblin.errors import ErrorCode, ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from habit_goblin.repository import HabitRepository

_EXPLANATIONS = {
    DueRule.DAILY: "daily cadence is due on an active in-bound local date",
    DueRule.WEEKLY_WEEKDAY: "weekly cadence includes this local weekday",
    DueRule.WEEKLY_OFF_DAY: "weekly cadence excludes this local weekday",
    DueRule.BEFORE_START: "local date is before the Habit start date",
    DueRule.AFTER_END: "local date is after the Habit end date",
    DueRule.PAUSED: "Habit was paused at the evaluation cutoff",
    DueRule.ARCHIVED: "Habit was archived at the evaluation cutoff",
}

_HOST_DEPENDENT_TIMEZONES = frozenset({"localtime", "posixrules"})


def _system_clock() -> datetime:
    return datetime.now(UTC)


class RecurrenceService:
    """Evaluate owner Habits without relying on the host calendar or timezone."""

    def __init__(
        self,
        repository: HabitRepository,
        *,
        clock: Callable[[], datetime] = _system_clock,
    ) -> None:
        self._repository = repository
        self._clock = clock

    def today(
        self,
        *,
        owner_id: str,
        timezone: str,
        local_date: date | None = None,
    ) -> TodayEvaluation:
        """Evaluate every owned Habit for a derived or explicit local date."""
        zone = self._validated_zone(timezone)
        now = self._validated_now()
        evaluated_date = local_date or now.astimezone(zone).date()
        habits = tuple(
            self._evaluate_habit(
                habit=habit,
                local_date=evaluated_date,
                zone=zone,
                now=now,
            )
            for habit in self._repository.list_habits(owner_id)
        )
        return TodayEvaluation(
            evaluated_at=now,
            local_date=evaluated_date,
            timezone=timezone,
            habits=habits,
        )

    def _validated_now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValidationError(ErrorCode.EVALUATION_CLOCK_INVALID)
        return now.astimezone(UTC)

    @staticmethod
    def _validated_zone(name: str) -> ZoneInfo:
        if (
            name in _HOST_DEPENDENT_TIMEZONES
            or name.startswith(("posix/", "right/"))
            or name not in available_timezones()
        ):
            raise ValidationError(ErrorCode.TIMEZONE_INVALID)
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ValidationError(ErrorCode.TIMEZONE_INVALID) from error

    def _evaluate_habit(
        self,
        *,
        habit: Habit,
        local_date: date,
        zone: ZoneInfo,
        now: datetime,
    ) -> HabitDueEvaluation:
        cadence = self._effective_cadence(habit.id, local_date)
        state = self._state_at_cutoff(habit.id, local_date, zone, now)
        rule = self._rule(habit, cadence, state, local_date)
        observations = tuple(
            event
            for event in self._repository.list_events(habit.id)
            if event.occurred_at.astimezone(zone).date() == local_date
        )
        return HabitDueEvaluation(
            habit=habit,
            cadence=cadence,
            due=rule in {DueRule.DAILY, DueRule.WEEKLY_WEEKDAY},
            rule=rule,
            explanation=_EXPLANATIONS[rule],
            observations=observations,
        )

    def _effective_cadence(self, habit_id: str, local_date: date) -> Cadence:
        revisions = self._repository.cadence_history(habit_id)
        effective = [item for item in revisions if item.effective_on <= local_date]
        selected = (
            max(effective, key=self._revision_date)
            if effective
            else min(revisions, key=self._revision_date)
        )
        return selected.cadence

    @staticmethod
    def _revision_date(revision: CadenceRevision) -> date:
        return revision.effective_on

    def _state_at_cutoff(
        self,
        habit_id: str,
        local_date: date,
        zone: ZoneInfo,
        now: datetime,
    ) -> HabitState:
        current_local_date = now.astimezone(zone).date()
        cutoff = now
        include_cutoff = True
        if local_date < current_local_date:
            next_date = local_date + timedelta(days=1)
            cutoff = datetime.combine(next_date, time.min, tzinfo=zone).astimezone(UTC)
            include_cutoff = False
        state = HabitState.ACTIVE
        for event in self._repository.lifecycle_history(habit_id):
            if not self._event_precedes(event, cutoff, include_cutoff):
                break
            state = self._transitioned_state(state, event.transition)
        return state

    @staticmethod
    def _event_precedes(
        event: LifecycleEvent,
        cutoff: datetime,
        include_cutoff: bool,
    ) -> bool:
        occurred_at = event.occurred_at.astimezone(UTC)
        return occurred_at <= cutoff if include_cutoff else occurred_at < cutoff

    @staticmethod
    def _transitioned_state(state: HabitState, transition: Transition) -> HabitState:
        if state is HabitState.ARCHIVED:
            return state
        if transition is Transition.PAUSE:
            return HabitState.PAUSED
        if transition is Transition.RESUME:
            return HabitState.ACTIVE
        return HabitState.ARCHIVED

    @staticmethod
    def _rule(
        habit: Habit,
        cadence: Cadence,
        state: HabitState,
        local_date: date,
    ) -> DueRule:
        if local_date < habit.start_date:
            return DueRule.BEFORE_START
        if habit.end_date is not None and local_date > habit.end_date:
            return DueRule.AFTER_END
        if state is HabitState.ARCHIVED:
            return DueRule.ARCHIVED
        if state is HabitState.PAUSED:
            return DueRule.PAUSED
        if cadence.frequency_unit == "per_day":
            return DueRule.DAILY
        weekday = WEEKDAYS[local_date.weekday()]
        if weekday in cadence.days_of_week:
            return DueRule.WEEKLY_WEEKDAY
        return DueRule.WEEKLY_OFF_DAY
