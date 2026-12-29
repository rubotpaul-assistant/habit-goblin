"""Owner-scoped Habit application service shared by every adapter."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from typing import TYPE_CHECKING
from uuid import uuid4

from habit_goblin.domain import (
    Cadence,
    CadenceRevision,
    CompletionHistory,
    EventDeletionReceipt,
    EventKind,
    EventOperation,
    EventPatch,
    ExperimentReview,
    Habit,
    HabitCreateIdempotencyRequest,
    HabitEvent,
    HabitPatch,
    HabitState,
    IdempotencyRequest,
    LifecycleEvent,
    OwnerDataExport,
    OwnerErasureReceipt,
    Reminder,
    ReminderDeletionReceipt,
    ReminderDispatchEvaluation,
    ReminderIdempotencyRequest,
    ReminderOperation,
    ReminderPatch,
    ReviewDecision,
    ReviewIdempotencyRequest,
    TodayEvaluation,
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
from habit_goblin.recurrence import RecurrenceService
from habit_goblin.timezones import validated_zone

if TYPE_CHECKING:
    from collections.abc import Callable

    from habit_goblin.repository import HabitRepository

_HISTORY_SPAN = timedelta(days=365)


class HabitService:
    """Enforce Habit invariants independently of HTTP, MCP, or Adepthood."""

    def __init__(
        self,
        repository: HabitRepository,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repository = repository
        self._recurrence = (
            RecurrenceService(repository)
            if clock is None
            else RecurrenceService(repository, clock=clock)
        )

    def today(
        self,
        *,
        owner_id: str,
        timezone: str,
        local_date: date | None = None,
    ) -> TodayEvaluation:
        """Evaluate every owned Habit on one trusted local calendar."""
        return self._recurrence.today(
            owner_id=owner_id,
            timezone=timezone,
            local_date=local_date,
        )

    def default_timezone(self, *, owner_id: str) -> str:
        """Return the zone most of the owner's reminders use, or UTC without any."""
        zones = Counter(
            reminder.timezone
            for habit in self.list_habits(owner_id=owner_id)
            for reminder in self.list_reminders(owner_id=owner_id, habit_id=habit.id)
        )
        return zones.most_common(1)[0][0] if zones else "UTC"

    def completion_history(
        self, *, owner_id: str, now: datetime
    ) -> list[CompletionHistory]:
        """List a year of completions for each habit that isn't archived."""
        return [
            CompletionHistory(
                name=habit.name, done=self._completions(owner_id, habit.id, now)
            )
            for habit in self.list_habits(owner_id=owner_id)
            if habit.state is not HabitState.ARCHIVED
        ]

    def _completions(
        self, owner_id: str, habit_id: str, now: datetime
    ) -> tuple[datetime, ...]:
        """Return when a habit was completed, oldest first."""
        return tuple(
            event.occurred_at
            for event in self.list_events(owner_id=owner_id, habit_id=habit_id)
            if event.kind is EventKind.COMPLETION
            and now - _HISTORY_SPAN < event.occurred_at <= now
        )

    def reminders_due(self, *, owner_id: str) -> ReminderDispatchEvaluation:
        """Evaluate owned reminder occurrences against the injected UTC clock."""
        return self._recurrence.reminders_due(owner_id=owner_id)

    def create_habit(
        self,
        *,
        owner_id: str,
        name: str,
        start_date: date,
        cadence: Cadence,
        intention: str | None = None,
        smallest_completion_unit: float = 1.0,
        idempotency_key: str | None = None,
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
        idempotency = (
            self._habit_create_idempotency_request(
                owner_id=clean_owner,
                key=idempotency_key,
                name=clean_name,
                intention=intention,
                start_date=start_date,
                smallest_completion_unit=smallest_completion_unit,
                cadence=cadence,
            )
            if idempotency_key is not None
            else None
        )
        return self._repository.create_habit(
            habit,
            CadenceRevision(
                habit_id=habit.id,
                effective_on=start_date,
                cadence=cadence,
            ),
            idempotency=idempotency,
        )

    def list_habits(self, *, owner_id: str) -> list[Habit]:
        """List every Habit belonging to one authenticated owner."""
        return self._repository.list_habits(owner_id)

    def export_owner_data(self, *, owner_id: str) -> OwnerDataExport:
        """Export the authenticated owner's complete authoritative data graph."""
        return self._repository.export_owner_data(owner_id)

    def erase_owner_data(self, *, owner_id: str) -> OwnerErasureReceipt:
        """Erase the authenticated owner's complete authoritative data graph."""
        return self._repository.erase_owner_data(owner_id)

    @staticmethod
    def _habit_create_idempotency_request(
        *,
        owner_id: str,
        key: str,
        name: str,
        intention: str | None,
        start_date: date,
        smallest_completion_unit: float,
        cadence: Cadence,
    ) -> HabitCreateIdempotencyRequest:
        clean_key = key.strip()
        if not clean_key or len(clean_key) > 200:
            raise ValidationError(ErrorCode.HABIT_IDEMPOTENCY_KEY_INVALID)
        payload = {
            "name": name,
            "intention": intention,
            "start_date": start_date.isoformat(),
            "smallest_completion_unit": smallest_completion_unit,
            "cadence": HabitService._canonical_patch_value(cadence),
        }
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        return HabitCreateIdempotencyRequest(
            owner_id=owner_id,
            key=clean_key,
            request_hash=hashlib.sha256(encoded).hexdigest(),
        )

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
        self._require_chronological_transition(habit.id, now)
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

    def _require_chronological_transition(
        self, habit_id: str, occurred_at: datetime
    ) -> None:
        history = self._repository.lifecycle_history(habit_id)
        if history and occurred_at.astimezone(UTC) < history[-1].occurred_at.astimezone(
            UTC
        ):
            raise ConflictError(ErrorCode.LIFECYCLE_OUT_OF_ORDER)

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

    def review_experiment(
        self,
        *,
        owner_id: str,
        habit_id: str,
        energy_answer: str,
        friction_answer: str,
        decision: ReviewDecision,
        reviewed_at: datetime,
        today: date,
        idempotency_key: str,
        reflection: str | None = None,
        revision: HabitPatch | None = None,
    ) -> ExperimentReview:
        """Persist explicit answers and atomically apply the chosen effect."""
        energy = energy_answer.strip()
        friction = friction_answer.strip()
        if not energy or not friction:
            raise ValidationError(ErrorCode.REVIEW_ANSWER_INVALID)
        review = ExperimentReview(
            id=str(uuid4()),
            owner_id=owner_id,
            habit_id=habit_id,
            energy_answer=energy,
            friction_answer=friction,
            decision=decision,
            reflection=reflection,
            reviewed_at=reviewed_at,
        )
        request = self._review_idempotency_request(
            owner_id=owner_id,
            key=idempotency_key,
            review=review,
            revision=revision,
        )
        replayed = self._repository.replay_review(request)
        if replayed is not None:
            return replayed
        habit = self.get_habit(owner_id=owner_id, habit_id=habit_id)
        try:
            saved_habit, cadence_revision, lifecycle_event = self._review_effect(
                habit=habit,
                decision=decision,
                revision=revision,
                reviewed_at=review.reviewed_at,
                today=today,
            )
            if lifecycle_event is not None:
                self._require_chronological_transition(habit_id, reviewed_at)
        except ConflictError:
            replayed = self._repository.replay_review(request)
            if replayed is not None:
                return replayed
            raise
        return self._repository.save_review(
            review,
            idempotency=request,
            habit=saved_habit,
            cadence_revision=cadence_revision,
            lifecycle_event=lifecycle_event,
        )

    def list_reviews(self, *, owner_id: str, habit_id: str) -> list[ExperimentReview]:
        """Return experiment reviews for one owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        return self._repository.list_reviews(habit_id)

    def get_review(
        self,
        *,
        owner_id: str,
        habit_id: str,
        review_id: str,
    ) -> ExperimentReview:
        """Load one review without exposing records outside the owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        review = self._repository.get_review(review_id)
        if review is None or review.habit_id != habit_id:
            raise NotFoundError(ErrorCode.REVIEW_NOT_FOUND)
        return review

    def clear_review_reflection(
        self,
        *,
        owner_id: str,
        habit_id: str,
        review_id: str,
    ) -> ExperimentReview:
        """Purge optional private prose while retaining content-free history."""
        self.get_review(
            owner_id=owner_id,
            habit_id=habit_id,
            review_id=review_id,
        )
        cleared = self._repository.clear_review_reflection(review_id)
        if cleared is None:
            raise NotFoundError(ErrorCode.REVIEW_NOT_FOUND)
        return cleared

    def create_reminder(
        self,
        *,
        owner_id: str,
        habit_id: str,
        local_time: time,
        timezone: str,
        idempotency_key: str,
    ) -> Reminder:
        """Create one portable local wall-clock reminder for an owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        validated_zone(timezone)
        reminder = Reminder(
            id=str(uuid4()),
            owner_id=owner_id,
            habit_id=habit_id,
            local_time=local_time,
            timezone=timezone,
        )
        request = self._reminder_idempotency_request(
            owner_id=owner_id,
            operation=ReminderOperation.CREATE,
            key=idempotency_key,
            payload=self._reminder_payload(reminder),
        )
        replayed = self._repository.replay_reminder_mutation(request)
        if replayed is not None:
            return self._require_replayed_reminder(replayed)
        saved = self._repository.create_reminder(reminder, idempotency=request)
        return self._require_replayed_reminder(saved)

    def list_reminders(self, *, owner_id: str, habit_id: str) -> list[Reminder]:
        """Return local wall-clock reminders for one owned Habit."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        return self._repository.list_reminders(habit_id)

    def update_reminder(
        self,
        *,
        owner_id: str,
        habit_id: str,
        reminder_id: str,
        expected_version: int,
        patch: ReminderPatch,
        idempotency_key: str,
    ) -> Reminder:
        """Edit one reminder using optimistic concurrency and durable retries."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        request = self._reminder_idempotency_request(
            owner_id=owner_id,
            operation=ReminderOperation.UPDATE,
            key=idempotency_key,
            payload={
                "habit_id": habit_id,
                "reminder_id": reminder_id,
                "expected_version": expected_version,
                "local_time": self._canonical_patch_value(patch.local_time),
                "timezone": self._canonical_patch_value(patch.timezone),
            },
        )
        replayed = self._repository.replay_reminder_mutation(request)
        if replayed is not None:
            return self._require_replayed_reminder(replayed)
        reminder = self._owned_reminder(
            owner_id=owner_id,
            habit_id=habit_id,
            reminder_id=reminder_id,
        )
        if reminder.version != expected_version:
            replayed = self._repository.replay_reminder_mutation(request)
            if replayed is not None:
                return self._require_replayed_reminder(replayed)
            raise ConflictError(ErrorCode.REMINDER_CONCURRENT_UPDATE)
        local_time = (
            reminder.local_time
            if isinstance(patch.local_time, UnsetType)
            else patch.local_time
        )
        timezone = (
            reminder.timezone
            if isinstance(patch.timezone, UnsetType)
            else patch.timezone
        )
        validated_zone(timezone)
        updated = Reminder(
            id=reminder.id,
            owner_id=reminder.owner_id,
            habit_id=reminder.habit_id,
            local_time=local_time,
            timezone=timezone,
            version=reminder.version,
        )
        saved = self._repository.save_reminder(
            updated,
            expected_version=expected_version,
            idempotency=request,
        )
        return self._require_replayed_reminder(saved)

    def delete_reminder(
        self,
        *,
        owner_id: str,
        habit_id: str,
        reminder_id: str,
        expected_version: int,
        idempotency_key: str,
    ) -> ReminderDeletionReceipt:
        """Delete one reminder while retaining its durable retry receipt."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        request = self._reminder_idempotency_request(
            owner_id=owner_id,
            operation=ReminderOperation.DELETE,
            key=idempotency_key,
            payload={
                "habit_id": habit_id,
                "reminder_id": reminder_id,
                "expected_version": expected_version,
            },
        )
        replayed = self._repository.replay_reminder_mutation(request)
        if isinstance(replayed, ReminderDeletionReceipt):
            return replayed
        try:
            self._owned_reminder(
                owner_id=owner_id,
                habit_id=habit_id,
                reminder_id=reminder_id,
            )
        except NotFoundError:
            replayed = self._repository.replay_reminder_mutation(request)
            if isinstance(replayed, ReminderDeletionReceipt):
                return replayed
            raise
        return self._repository.delete_reminder(
            reminder_id,
            expected_version=expected_version,
            idempotency=request,
        )

    @staticmethod
    def _reminder_payload(reminder: Reminder) -> dict[str, object]:
        return {
            "habit_id": reminder.habit_id,
            "local_time": reminder.local_time.isoformat(),
            "timezone": reminder.timezone,
        }

    @staticmethod
    def _reminder_idempotency_request(
        *,
        owner_id: str,
        operation: ReminderOperation,
        key: str,
        payload: dict[str, object],
    ) -> ReminderIdempotencyRequest:
        clean_key = key.strip()
        if not clean_key or len(clean_key) > 200:
            raise ValidationError(ErrorCode.REMINDER_IDEMPOTENCY_KEY_INVALID)
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        return ReminderIdempotencyRequest(
            owner_id=owner_id,
            operation=operation,
            key=clean_key,
            request_hash=hashlib.sha256(encoded).hexdigest(),
        )

    @staticmethod
    def _require_replayed_reminder(
        result: Reminder | ReminderDeletionReceipt,
    ) -> Reminder:
        if isinstance(result, ReminderDeletionReceipt):
            raise NotFoundError(ErrorCode.REMINDER_NOT_FOUND)
        return result

    def _owned_reminder(
        self,
        *,
        owner_id: str,
        habit_id: str,
        reminder_id: str,
    ) -> Reminder:
        reminder = self._repository.get_reminder(reminder_id)
        if (
            reminder is None
            or reminder.owner_id != owner_id
            or reminder.habit_id != habit_id
        ):
            raise NotFoundError(ErrorCode.REMINDER_NOT_FOUND)
        return reminder

    def _review_effect(
        self,
        *,
        habit: Habit,
        decision: ReviewDecision,
        revision: HabitPatch | None,
        reviewed_at: datetime,
        today: date,
    ) -> tuple[Habit | None, CadenceRevision | None, LifecycleEvent | None]:
        if decision is ReviewDecision.REVISE:
            return self._revision_effect(habit=habit, revision=revision, today=today)
        if revision is not None:
            raise ValidationError(ErrorCode.REVIEW_REVISION_NOT_ALLOWED)
        if decision is ReviewDecision.KEEP:
            return None, None, None
        if decision is ReviewDecision.PAUSE:
            return self._review_transition_effect(
                habit=habit,
                transition=Transition.PAUSE,
                occurred_at=reviewed_at,
            )
        return self._review_transition_effect(
            habit=habit,
            transition=Transition.ARCHIVE,
            occurred_at=reviewed_at,
        )

    def _revision_effect(
        self,
        *,
        habit: Habit,
        revision: HabitPatch | None,
        today: date,
    ) -> tuple[Habit, CadenceRevision | None, None]:
        if revision is None or not self._patch_has_value(revision):
            raise ValidationError(ErrorCode.REVIEW_REVISION_REQUIRED)
        revised = deepcopy(habit)
        self._apply_text_patch(habit=revised, patch=revision)
        self._apply_date_patch(habit=revised, patch=revision)
        self._apply_smallest_unit_patch(habit=revised, patch=revision)
        cadence = self._build_cadence_revision(
            habit=revised,
            patch=revision,
            today=today,
        )
        return revised, cadence, None

    @staticmethod
    def _review_transition_effect(
        *,
        habit: Habit,
        transition: Transition,
        occurred_at: datetime,
    ) -> tuple[Habit | None, None, LifecycleEvent | None]:
        changed = deepcopy(habit)
        if transition is Transition.PAUSE:
            if changed.state is HabitState.ARCHIVED:
                raise ConflictError(ErrorCode.ARCHIVED_HABIT_CANNOT_PAUSE)
            if changed.state is HabitState.PAUSED:
                return None, None, None
            changed.state = HabitState.PAUSED
            changed.paused_at = occurred_at
        else:
            if changed.state is HabitState.ARCHIVED:
                return None, None, None
            changed.state = HabitState.ARCHIVED
            changed.archived_at = occurred_at
            changed.paused_at = None
        return (
            changed,
            None,
            LifecycleEvent(
                id=str(uuid4()),
                habit_id=habit.id,
                transition=transition,
                occurred_at=occurred_at,
            ),
        )

    @staticmethod
    def _patch_has_value(patch: HabitPatch) -> bool:
        return any(
            not isinstance(value, UnsetType)
            for value in (
                patch.name,
                patch.intention,
                patch.end_date,
                patch.review_date,
                patch.smallest_completion_unit,
                patch.cadence,
                patch.cadence_effective_on,
            )
        )

    @staticmethod
    def _review_idempotency_request(
        *,
        owner_id: str,
        key: str,
        review: ExperimentReview,
        revision: HabitPatch | None,
    ) -> ReviewIdempotencyRequest:
        clean_key = key.strip()
        if not clean_key or len(clean_key) > 200:
            raise ValidationError(ErrorCode.REVIEW_IDEMPOTENCY_KEY_INVALID)
        payload = {
            "habit_id": review.habit_id,
            "energy_answer": review.energy_answer,
            "friction_answer": review.friction_answer,
            "decision": review.decision.value,
            "reflection": review.reflection,
            "reviewed_at": review.reviewed_at.isoformat(),
            "revision": HabitService._habit_patch_payload(revision),
        }
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        return ReviewIdempotencyRequest(
            owner_id=owner_id,
            key=clean_key,
            request_hash=hashlib.sha256(encoded).hexdigest(),
        )

    @staticmethod
    def _habit_patch_payload(patch: HabitPatch | None) -> object:
        if patch is None:
            return None
        return {
            "name": HabitService._canonical_patch_value(patch.name),
            "intention": HabitService._canonical_patch_value(patch.intention),
            "end_date": HabitService._canonical_patch_value(patch.end_date),
            "review_date": HabitService._canonical_patch_value(patch.review_date),
            "smallest_completion_unit": HabitService._canonical_patch_value(
                patch.smallest_completion_unit
            ),
            "cadence": HabitService._canonical_patch_value(patch.cadence),
            "cadence_effective_on": HabitService._canonical_patch_value(
                patch.cadence_effective_on
            ),
        }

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
        request = self._idempotency_request(
            owner_id=owner_id,
            operation=EventOperation.CREATE,
            key=idempotency_key,
            payload=self._event_payload(event),
        )
        replayed = self._repository.replay_event_mutation(request)
        if replayed is not None:
            return self._require_replayed_event(replayed)
        saved = self._repository.create_event(event, idempotency=request)
        return self._require_replayed_event(saved)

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
        idempotency_key: str,
    ) -> HabitEvent:
        """Correct mutable observation facts without rewriting creation time."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        request = self._idempotency_request(
            owner_id=owner_id,
            operation=EventOperation.UPDATE,
            key=idempotency_key,
            payload={
                "habit_id": habit_id,
                "event_id": event_id,
                "expected_version": expected_version,
                "patch": self._event_patch_payload(patch),
            },
        )
        replayed = self._repository.replay_event_mutation(request)
        if replayed is not None:
            return self._require_replayed_event(replayed)
        event = self._owned_event(
            owner_id=owner_id,
            habit_id=habit_id,
            event_id=event_id,
        )
        if event.version != expected_version:
            replayed = self._repository.replay_event_mutation(request)
            if replayed is not None:
                return self._require_replayed_event(replayed)
            raise ConflictError(ErrorCode.EVENT_CONCURRENT_UPDATE)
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
        saved = self._repository.save_event(
            corrected,
            expected_version=expected_version,
            idempotency=request,
        )
        return self._require_replayed_event(saved)

    def delete_event(
        self,
        *,
        owner_id: str,
        habit_id: str,
        event_id: str,
        expected_version: int,
        idempotency_key: str,
    ) -> EventDeletionReceipt:
        """Delete an owned observation without fabricating replacement history."""
        self.get_habit(owner_id=owner_id, habit_id=habit_id)
        request = self._idempotency_request(
            owner_id=owner_id,
            operation=EventOperation.DELETE,
            key=idempotency_key,
            payload={
                "habit_id": habit_id,
                "event_id": event_id,
                "expected_version": expected_version,
            },
        )
        replayed = self._repository.replay_event_mutation(request)
        if isinstance(replayed, EventDeletionReceipt):
            return replayed
        try:
            self._owned_event(
                owner_id=owner_id,
                habit_id=habit_id,
                event_id=event_id,
            )
        except NotFoundError:
            replayed = self._repository.replay_event_mutation(request)
            if isinstance(replayed, EventDeletionReceipt):
                return replayed
            raise
        return self._repository.delete_event(
            event_id,
            expected_version=expected_version,
            idempotency=request,
        )

    @staticmethod
    def _event_payload(event: HabitEvent) -> dict[str, object]:
        return {
            "habit_id": event.habit_id,
            "kind": event.kind.value,
            "occurred_at": event.occurred_at.isoformat(),
            "quantity": event.quantity,
            "unit": event.unit,
            "note": event.note,
        }

    @staticmethod
    def _event_patch_payload(patch: EventPatch) -> dict[str, object]:
        return {
            "kind": HabitService._canonical_patch_value(patch.kind),
            "occurred_at": HabitService._canonical_patch_value(patch.occurred_at),
            "quantity": HabitService._canonical_patch_value(patch.quantity),
            "unit": HabitService._canonical_patch_value(patch.unit),
            "note": HabitService._canonical_patch_value(patch.note),
        }

    @staticmethod
    def _canonical_patch_value(value: object) -> object:
        if isinstance(value, UnsetType):
            return {"omitted": True}
        if isinstance(value, EventKind):
            return value.value
        if isinstance(value, Cadence):
            return {
                "target": value.target,
                "target_unit": value.target_unit,
                "frequency_unit": value.frequency_unit,
                "days_of_week": value.days_of_week,
            }
        if isinstance(value, date | datetime | time):
            return value.isoformat()
        return value

    @staticmethod
    def _idempotency_request(
        *,
        owner_id: str,
        operation: EventOperation,
        key: str,
        payload: dict[str, object],
    ) -> IdempotencyRequest:
        clean_key = key.strip()
        if not clean_key or len(clean_key) > 200:
            raise ValidationError(ErrorCode.EVENT_IDEMPOTENCY_KEY_INVALID)
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        return IdempotencyRequest(
            owner_id=owner_id,
            operation=operation,
            key=clean_key,
            request_hash=hashlib.sha256(encoded).hexdigest(),
        )

    @staticmethod
    def _require_replayed_event(
        result: HabitEvent | EventDeletionReceipt,
    ) -> HabitEvent:
        if isinstance(result, EventDeletionReceipt):
            raise NotFoundError(ErrorCode.EVENT_NOT_FOUND)
        return result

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
