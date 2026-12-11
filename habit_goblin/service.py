"""Owner-scoped Habit application service shared by every adapter."""

from __future__ import annotations

from math import isfinite
from typing import TYPE_CHECKING
from uuid import uuid4

from habit_goblin.domain import (
    Cadence,
    CadenceRevision,
    EventKind,
    EventPatch,
    Habit,
    HabitEvent,
    HabitPatch,
    HabitState,
    LifecycleEvent,
    Transition,
    TransitionResult,
    UnsetType,
)
from habit_goblin.errors import (
    ConflictError,
    ErrorCode,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)

if TYPE_CHECKING:
    from datetime import date, datetime

    from habit_goblin.repository import HabitRepository


class HabitService:
    """Enforce Habit invariants independently of HTTP, MCP, or Adepthood."""

    def __init__(self, repository: HabitRepository) -> None:
        self._repository = repository

    def create_habit(
        self,
        *,
        owner_id: str,
        name: str,
        start_date: date,
        cadence: Cadence,
        intention: str | None = None,
        smallest_completion_unit: float = 1.0,
    ) -> Habit:
        """Create a service-owned Habit and its initial cadence revision."""
        clean_owner = owner_id.strip()
        clean_name = name.strip()
        if not clean_owner or not clean_name:
            raise ValidationError(ErrorCode.HABIT_CREATE_INVALID)
        self._validate_smallest_unit(smallest_completion_unit)
        habit = Habit(
            id=str(uuid4()),
            owner_id=clean_owner,
            name=clean_name,
            intention=intention,
            start_date=start_date,
            cadence=cadence,
            smallest_completion_unit=smallest_completion_unit,
        )
        self._repository.create_habit(
            habit,
            CadenceRevision(
                habit_id=habit.id,
                effective_on=start_date,
                cadence=cadence,
            ),
        )
        return habit

    def get_habit(self, *, owner_id: str, habit_id: str) -> Habit:
        """Load one Habit and enforce owner isolation."""
        habit = self._repository.get_habit(habit_id)
        if habit is None:
            raise NotFoundError(ErrorCode.HABIT_NOT_FOUND)
        if habit.owner_id != owner_id:
            raise ForbiddenError(ErrorCode.HABIT_FORBIDDEN)
        return habit

    def patch_habit(
        self,
        *,
        owner_id: str,
        habit_id: str,
        patch: HabitPatch,
        today: date,
    ) -> Habit:
        """Apply an atomic scalar edit and optional future cadence revision."""
        habit = self.get_habit(owner_id=owner_id, habit_id=habit_id)
        self._apply_text_patch(habit=habit, patch=patch)
        self._apply_date_patch(habit=habit, patch=patch)
        self._apply_smallest_unit_patch(habit=habit, patch=patch)
        revision = self._build_cadence_revision(habit=habit, patch=patch, today=today)
        self._repository.save_habit(habit, revision)
        return habit

    @staticmethod
    def _apply_text_patch(*, habit: Habit, patch: HabitPatch) -> None:
        if not isinstance(patch.name, UnsetType):
            if patch.name is None:
                raise ValidationError(ErrorCode.HABIT_NAME_EMPTY)
            clean_name = patch.name.strip()
            if not clean_name:
                raise ValidationError(ErrorCode.HABIT_NAME_EMPTY)
            habit.name = clean_name
        if not isinstance(patch.intention, UnsetType):
            habit.intention = patch.intention

    @staticmethod
    def _apply_date_patch(*, habit: Habit, patch: HabitPatch) -> None:
        if not isinstance(patch.end_date, UnsetType):
            if patch.end_date is not None and patch.end_date < habit.start_date:
                raise ValidationError(ErrorCode.HABIT_END_BEFORE_START)
            habit.end_date = patch.end_date
        if not isinstance(patch.review_date, UnsetType):
            habit.review_date = patch.review_date

    def _apply_smallest_unit_patch(self, *, habit: Habit, patch: HabitPatch) -> None:
        if not isinstance(patch.smallest_completion_unit, UnsetType):
            if patch.smallest_completion_unit is None:
                raise ValidationError(ErrorCode.SMALLEST_UNIT_INVALID)
            self._validate_smallest_unit(patch.smallest_completion_unit)
            habit.smallest_completion_unit = patch.smallest_completion_unit

    def transition_habit(
        self,
        *,
        owner_id: str,
        habit_id: str,
        transition: Transition,
        now: datetime,
    ) -> TransitionResult:
        """Apply an idempotent transition and retain real transition history."""
        if now.utcoffset() is None:
            raise ValidationError(ErrorCode.LIFECYCLE_TIMESTAMP_INVALID)
        habit = self.get_habit(owner_id=owner_id, habit_id=habit_id)
        if transition is Transition.PAUSE:
            if habit.state is HabitState.PAUSED:
                return TransitionResult(habit=habit, changed=False)
            if habit.state is HabitState.ARCHIVED:
                raise ConflictError(ErrorCode.ARCHIVED_HABIT_CANNOT_PAUSE)
            habit.state = HabitState.PAUSED
            habit.paused_at = now
        elif transition is Transition.RESUME:
            if habit.state is HabitState.ACTIVE:
                return TransitionResult(habit=habit, changed=False)
            if habit.state is HabitState.ARCHIVED:
                raise ConflictError(ErrorCode.ARCHIVED_HABIT_CANNOT_RESUME)
            habit.state = HabitState.ACTIVE
            habit.paused_at = None
        else:
            if habit.state is HabitState.ARCHIVED:
                return TransitionResult(habit=habit, changed=False)
            habit.state = HabitState.ARCHIVED
            habit.archived_at = now
            habit.paused_at = None
        self._repository.save_transition(
            habit,
            LifecycleEvent(
                id=str(uuid4()),
                habit_id=habit.id,
                transition=transition,
                occurred_at=now,
            ),
        )
        return TransitionResult(habit=habit, changed=True)

    def cadence_history(self, *, owner_id: str, habit_id: str) -> list[CadenceRevision]:
        """Return effective-dated cadence history for an owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        return self._repository.cadence_history(habit_id)

    def lifecycle_history(
        self, *, owner_id: str, habit_id: str
    ) -> list[LifecycleEvent]:
        """Return real lifecycle transitions for an owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        return self._repository.lifecycle_history(habit_id)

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
    ) -> HabitEvent:
        """Record one explicit observation for an owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        event = HabitEvent(
            id=str(uuid4()),
            owner_id=owner_id,
            habit_id=habit_id,
            kind=kind,
            occurred_at=occurred_at,
            created_at=created_at,
            quantity=quantity,
            unit=unit,
            note=note,
        )
        self._repository.create_event(event)
        return event

    def list_events(self, *, owner_id: str, habit_id: str) -> list[HabitEvent]:
        """Return effective-time observations for an owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        return self._repository.list_events(habit_id)

    def update_event(
        self,
        *,
        owner_id: str,
        habit_id: str,
        event_id: str,
        expected_version: int,
        patch: EventPatch,
    ) -> HabitEvent:
        """Correct mutable observation facts without rewriting creation time."""
        event = self._owned_event(
            owner_id=owner_id,
            habit_id=habit_id,
            event_id=event_id,
        )
        corrected = HabitEvent(
            id=event.id,
            owner_id=event.owner_id,
            habit_id=event.habit_id,
            kind=event.kind if isinstance(patch.kind, UnsetType) else patch.kind,
            occurred_at=(
                event.occurred_at
                if isinstance(patch.occurred_at, UnsetType)
                else patch.occurred_at
            ),
            created_at=event.created_at,
            quantity=(
                event.quantity
                if isinstance(patch.quantity, UnsetType)
                else patch.quantity
            ),
            unit=event.unit if isinstance(patch.unit, UnsetType) else patch.unit,
            note=event.note if isinstance(patch.note, UnsetType) else patch.note,
            version=event.version,
        )
        return self._repository.save_event(
            corrected,
            expected_version=expected_version,
        )

    def delete_event(
        self,
        *,
        owner_id: str,
        habit_id: str,
        event_id: str,
        expected_version: int,
    ) -> None:
        """Delete an owned observation without fabricating replacement history."""
        self._owned_event(
            owner_id=owner_id,
            habit_id=habit_id,
            event_id=event_id,
        )
        self._repository.delete_event(event_id, expected_version=expected_version)

    def _owned_event(
        self,
        *,
        owner_id: str,
        habit_id: str,
        event_id: str,
    ) -> HabitEvent:
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        event = self._repository.get_event(event_id)
        if event is None or event.owner_id != owner_id or event.habit_id != habit_id:
            raise NotFoundError(ErrorCode.EVENT_NOT_FOUND)
        return event

    def _build_cadence_revision(
        self, *, habit: Habit, patch: HabitPatch, today: date
    ) -> CadenceRevision | None:
        cadence = patch.cadence
        effective_on = patch.cadence_effective_on
        cadence_supplied = not isinstance(cadence, UnsetType)
        effective_on_supplied = not isinstance(effective_on, UnsetType)
        if cadence_supplied != effective_on_supplied:
            raise ValidationError(ErrorCode.CADENCE_PATCH_INCOMPLETE)
        if not cadence_supplied:
            return None
        if cadence is None or effective_on is None:
            raise ValidationError(ErrorCode.CADENCE_PATCH_INCOMPLETE)
        if isinstance(cadence, UnsetType) or isinstance(effective_on, UnsetType):
            raise ValidationError(ErrorCode.CADENCE_PATCH_INCOMPLETE)
        if effective_on <= today:
            raise ValidationError(ErrorCode.CADENCE_REVISION_NOT_FUTURE)
        existing_dates = {
            revision.effective_on
            for revision in self._repository.cadence_history(habit.id)
        }
        if effective_on in existing_dates:
            raise ConflictError(ErrorCode.CADENCE_REVISION_CONFLICT)
        return CadenceRevision(
            habit_id=habit.id,
            effective_on=effective_on,
            cadence=cadence,
        )

    @staticmethod
    def _validate_smallest_unit(value: float) -> None:
        if not isfinite(value) or value <= 0:
            raise ValidationError(ErrorCode.SMALLEST_UNIT_INVALID)
