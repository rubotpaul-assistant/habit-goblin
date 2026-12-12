"""Repository contract with in-memory and service-owned SQLite storage."""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from threading import RLock
from typing import TYPE_CHECKING, Protocol

from habit_goblin.domain import (
    Cadence,
    CadenceRevision,
    EventDeletionReceipt,
    EventKind,
    EventOperation,
    ExperimentReview,
    Habit,
    HabitCreateIdempotencyRequest,
    HabitEvent,
    HabitExportRecord,
    HabitState,
    IdempotencyRequest,
    LifecycleEvent,
    OwnerDataExport,
    OwnerErasureReceipt,
    Reminder,
    ReminderDeletionReceipt,
    ReminderIdempotencyRequest,
    ReminderOperation,
    ReviewDecision,
    ReviewIdempotencyRequest,
    Transition,
)
from habit_goblin.errors import ConflictError, ErrorCode

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType


class HabitRepository(Protocol):
    """Persistence operations required by the application service."""

    def create_habit(
        self,
        habit: Habit,
        revision: CadenceRevision,
        *,
        idempotency: HabitCreateIdempotencyRequest | None = None,
    ) -> Habit:
        """Atomically persist a Habit and its initial cadence revision."""
        ...

    def replay_habit_create(
        self, request: HabitCreateIdempotencyRequest
    ) -> Habit | None:
        """Replay matching Habit creation or reject changed key reuse."""
        ...

    def get_habit(self, habit_id: str) -> Habit | None:
        """Load a Habit by its service-owned identifier."""
        ...

    def list_habits(self, owner_id: str) -> list[Habit]:
        """Return every Habit belonging to one authenticated owner."""
        ...

    def export_owner_data(self, owner_id: str) -> OwnerDataExport:
        """Return one consistent snapshot of an owner's complete data graph."""
        ...

    def erase_owner_data(self, owner_id: str) -> OwnerErasureReceipt:
        """Atomically erase every domain row and receipt owned by one subject."""
        ...

    def save_habit(
        self,
        habit: Habit,
        cadence_revision: CadenceRevision | None = None,
    ) -> None:
        """Atomically persist a Habit and optional cadence revision."""
        ...

    def save_transition(self, habit: Habit, event: LifecycleEvent) -> None:
        """Atomically persist lifecycle state and its history event."""
        ...

    def cadence_history(self, habit_id: str) -> list[CadenceRevision]:
        """Return cadence snapshots in effective order."""
        ...

    def lifecycle_history(self, habit_id: str) -> list[LifecycleEvent]:
        """Return lifecycle transitions in occurrence order."""
        ...

    def replay_event_mutation(
        self, request: IdempotencyRequest
    ) -> HabitEvent | EventDeletionReceipt | None:
        """Replay a matching mutation or reject changed key reuse."""
        ...

    def create_event(
        self,
        event: HabitEvent,
        *,
        idempotency: IdempotencyRequest,
    ) -> HabitEvent | EventDeletionReceipt:
        """Persist one owner-authored Habit observation."""
        ...

    def list_events(self, habit_id: str) -> list[HabitEvent]:
        """Return observations in effective-time order."""
        ...

    def get_event(self, event_id: str) -> HabitEvent | None:
        """Load one observation by its service-owned identifier."""
        ...

    def save_event(
        self,
        event: HabitEvent,
        *,
        expected_version: int,
        idempotency: IdempotencyRequest,
    ) -> HabitEvent | EventDeletionReceipt:
        """Persist a correction using optimistic concurrency."""
        ...

    def delete_event(
        self,
        event_id: str,
        *,
        expected_version: int,
        idempotency: IdempotencyRequest,
    ) -> EventDeletionReceipt:
        """Delete an observation using optimistic concurrency."""
        ...

    def replay_review(
        self, request: ReviewIdempotencyRequest
    ) -> ExperimentReview | None:
        """Replay a matching review or reject changed key reuse."""
        ...

    def save_review(
        self,
        review: ExperimentReview,
        *,
        idempotency: ReviewIdempotencyRequest,
        habit: Habit | None = None,
        cadence_revision: CadenceRevision | None = None,
        lifecycle_event: LifecycleEvent | None = None,
    ) -> ExperimentReview:
        """Atomically persist a review and its explicit Habit effect."""
        ...

    def list_reviews(self, habit_id: str) -> list[ExperimentReview]:
        """Return experiment reviews in authored order."""
        ...

    def get_review(self, review_id: str) -> ExperimentReview | None:
        """Load one experiment review by its service-owned identifier."""
        ...

    def clear_review_reflection(self, review_id: str) -> ExperimentReview | None:
        """Purge sensitive reflection prose while retaining decision history."""
        ...

    def replay_reminder_mutation(
        self, request: ReminderIdempotencyRequest
    ) -> Reminder | ReminderDeletionReceipt | None:
        """Replay a matching reminder mutation or reject changed key reuse."""
        ...

    def create_reminder(
        self,
        reminder: Reminder,
        *,
        idempotency: ReminderIdempotencyRequest,
    ) -> Reminder | ReminderDeletionReceipt:
        """Persist one owner-scoped reminder."""
        ...

    def list_reminders(self, habit_id: str) -> list[Reminder]:
        """Return reminders for one Habit in wall-clock order."""
        ...

    def get_reminder(self, reminder_id: str) -> Reminder | None:
        """Load one reminder by its service-owned identifier."""
        ...

    def save_reminder(
        self,
        reminder: Reminder,
        *,
        expected_version: int,
        idempotency: ReminderIdempotencyRequest,
    ) -> Reminder | ReminderDeletionReceipt:
        """Persist a reminder edit using optimistic concurrency."""
        ...

    def delete_reminder(
        self,
        reminder_id: str,
        *,
        expected_version: int,
        idempotency: ReminderIdempotencyRequest,
    ) -> ReminderDeletionReceipt:
        """Delete a reminder using optimistic concurrency."""
        ...


def _owner_data_export(
    repository: HabitRepository,
    habits: list[Habit],
) -> OwnerDataExport:
    records = tuple(
        HabitExportRecord(
            habit=habit,
            cadence_history=tuple(repository.cadence_history(habit.id)),
            lifecycle_history=tuple(repository.lifecycle_history(habit.id)),
            events=tuple(repository.list_events(habit.id)),
            reviews=tuple(repository.list_reviews(habit.id)),
            reminders=tuple(repository.list_reminders(habit.id)),
        )
        for habit in habits
    )
    return OwnerDataExport(
        format="habit-goblin-export",
        format_version=1,
        habits=records,
    )


@dataclass(frozen=True, slots=True)
class _IdempotencyReceipt:
    request_hash: str
    event_id: str
    deleted: bool


@dataclass(frozen=True, slots=True)
class _HabitCreateIdempotencyReceipt:
    request_hash: str
    habit_id: str


@dataclass(frozen=True, slots=True)
class _ReviewIdempotencyReceipt:
    request_hash: str
    review_id: str


@dataclass(frozen=True, slots=True)
class _ReminderIdempotencyReceipt:
    request_hash: str
    reminder_id: str
    deleted: bool


class InMemoryHabitRepository:
    """Isolated repository used by domain tests and local adapters."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._habits: dict[str, Habit] = {}
        self._cadences: dict[str, list[CadenceRevision]] = {}
        self._events: dict[str, list[LifecycleEvent]] = {}
        self._habit_events: dict[str, list[HabitEvent]] = {}
        self._reviews: dict[str, list[ExperimentReview]] = {}
        self._reminders: dict[str, list[Reminder]] = {}
        self._habit_create_receipts: dict[
            tuple[str, str], _HabitCreateIdempotencyReceipt
        ] = {}
        self._idempotency_receipts: dict[
            tuple[str, EventOperation, str], _IdempotencyReceipt
        ] = {}
        self._review_receipts: dict[tuple[str, str], _ReviewIdempotencyReceipt] = {}
        self._reminder_receipts: dict[
            tuple[str, ReminderOperation, str], _ReminderIdempotencyReceipt
        ] = {}

    def create_habit(
        self,
        habit: Habit,
        revision: CadenceRevision,
        *,
        idempotency: HabitCreateIdempotencyRequest | None = None,
    ) -> Habit:
        with self._lock:
            if idempotency is not None:
                replayed = self._replay_habit_create(idempotency)
                if replayed is not None:
                    return replayed
            self._habits[habit.id] = deepcopy(habit)
            self._cadences.setdefault(revision.habit_id, []).append(deepcopy(revision))
            if idempotency is not None:
                receipt_key = (idempotency.owner_id, idempotency.key)
                receipt = _HabitCreateIdempotencyReceipt(
                    request_hash=idempotency.request_hash,
                    habit_id=habit.id,
                )
                self._habit_create_receipts[receipt_key] = receipt
            return deepcopy(habit)

    def replay_habit_create(
        self, request: HabitCreateIdempotencyRequest
    ) -> Habit | None:
        with self._lock:
            return self._replay_habit_create(request)

    def _replay_habit_create(
        self, request: HabitCreateIdempotencyRequest
    ) -> Habit | None:
        receipt = self._habit_create_receipts.get((request.owner_id, request.key))
        if receipt is None:
            return None
        if receipt.request_hash != request.request_hash:
            raise ConflictError(ErrorCode.HABIT_IDEMPOTENCY_CONFLICT)
        return deepcopy(self._habits[receipt.habit_id])

    def get_habit(self, habit_id: str) -> Habit | None:
        habit = self._habits.get(habit_id)
        return deepcopy(habit) if habit is not None else None

    def list_habits(self, owner_id: str) -> list[Habit]:
        return deepcopy(
            sorted(
                (
                    habit
                    for habit in self._habits.values()
                    if habit.owner_id == owner_id
                ),
                key=lambda habit: (habit.name.casefold(), habit.id),
            )
        )

    def export_owner_data(self, owner_id: str) -> OwnerDataExport:
        """Snapshot the complete in-memory graph while owner writes are excluded."""
        with self._lock:
            return _owner_data_export(self, self.list_habits(owner_id))

    def erase_owner_data(self, owner_id: str) -> OwnerErasureReceipt:
        """Erase one owner's complete in-memory graph and retry receipts."""
        with self._lock:
            habit_ids = {
                habit.id
                for habit in self._habits.values()
                if habit.owner_id == owner_id
            }
            rows_erased = self._count_owner_domain_rows(habit_ids)
            rows_erased += self._count_owner_receipts(owner_id)
            self._erase_owner_habits(habit_ids)
            self._erase_habit_create_receipts(owner_id)
            self._erase_event_receipts(owner_id)
            self._erase_review_receipts(owner_id)
            self._erase_reminder_receipts(owner_id)
            return OwnerErasureReceipt(rows_erased=rows_erased)

    def _count_owner_domain_rows(self, habit_ids: set[str]) -> int:
        rows = len(habit_ids)
        rows += sum(len(self._cadences.get(habit_id, [])) for habit_id in habit_ids)
        rows += sum(len(self._events.get(habit_id, [])) for habit_id in habit_ids)
        rows += sum(len(self._habit_events.get(habit_id, [])) for habit_id in habit_ids)
        rows += sum(len(self._reviews.get(habit_id, [])) for habit_id in habit_ids)
        rows += sum(len(self._reminders.get(habit_id, [])) for habit_id in habit_ids)
        return rows

    def _count_owner_receipts(self, owner_id: str) -> int:
        rows = sum(1 for key in self._habit_create_receipts if key[0] == owner_id)
        rows += sum(1 for key in self._idempotency_receipts if key[0] == owner_id)
        rows += sum(1 for key in self._review_receipts if key[0] == owner_id)
        rows += sum(1 for key in self._reminder_receipts if key[0] == owner_id)
        return rows

    def _erase_owner_habits(self, habit_ids: set[str]) -> None:
        for habit_id in habit_ids:
            self._habits.pop(habit_id, None)
            self._cadences.pop(habit_id, None)
            self._events.pop(habit_id, None)
            self._habit_events.pop(habit_id, None)
            self._reviews.pop(habit_id, None)
            self._reminders.pop(habit_id, None)

    def _erase_habit_create_receipts(self, owner_id: str) -> None:
        for key in [key for key in self._habit_create_receipts if key[0] == owner_id]:
            del self._habit_create_receipts[key]

    def _erase_event_receipts(self, owner_id: str) -> None:
        for key in [key for key in self._idempotency_receipts if key[0] == owner_id]:
            del self._idempotency_receipts[key]

    def _erase_review_receipts(self, owner_id: str) -> None:
        for key in [key for key in self._review_receipts if key[0] == owner_id]:
            del self._review_receipts[key]

    def _erase_reminder_receipts(self, owner_id: str) -> None:
        for key in [key for key in self._reminder_receipts if key[0] == owner_id]:
            del self._reminder_receipts[key]

    def save_habit(
        self,
        habit: Habit,
        cadence_revision: CadenceRevision | None = None,
    ) -> None:
        with self._lock:
            self._assert_current_version(habit)
            saved = deepcopy(habit)
            saved.version += 1
            if cadence_revision is not None:
                self._cadences.setdefault(cadence_revision.habit_id, []).append(
                    deepcopy(cadence_revision)
                )
            self._habits[habit.id] = saved
            habit.version = saved.version

    def save_transition(self, habit: Habit, event: LifecycleEvent) -> None:
        with self._lock:
            self._assert_current_version(habit)
            saved = deepcopy(habit)
            saved.version += 1
            self._events.setdefault(event.habit_id, []).append(deepcopy(event))
            self._habits[habit.id] = saved
            habit.version = saved.version

    def cadence_history(self, habit_id: str) -> list[CadenceRevision]:
        revisions = self._cadences.get(habit_id, [])
        return deepcopy(sorted(revisions, key=lambda revision: revision.effective_on))

    def lifecycle_history(self, habit_id: str) -> list[LifecycleEvent]:
        events = self._events.get(habit_id, [])
        return deepcopy(sorted(events, key=lambda event: event.occurred_at))

    def replay_event_mutation(
        self, request: IdempotencyRequest
    ) -> HabitEvent | EventDeletionReceipt | None:
        with self._lock:
            return self._replay_event_mutation(request)

    def _replay_event_mutation(
        self, request: IdempotencyRequest
    ) -> HabitEvent | EventDeletionReceipt | None:
        receipt = self._idempotency_receipts.get(self._receipt_key(request))
        if receipt is None:
            return None
        if receipt.request_hash != request.request_hash:
            raise ConflictError(ErrorCode.EVENT_IDEMPOTENCY_CONFLICT)
        event = self._get_event(receipt.event_id)
        if receipt.deleted or event is None:
            return EventDeletionReceipt(event_id=receipt.event_id, replayed=True)
        return replace(event, replayed=True)

    def create_event(
        self,
        event: HabitEvent,
        *,
        idempotency: IdempotencyRequest,
    ) -> HabitEvent | EventDeletionReceipt:
        with self._lock:
            replayed = self._replay_event_mutation(idempotency)
            if replayed is not None:
                return replayed
            self._assert_owned_parent(event.habit_id, event.owner_id)
            self._habit_events.setdefault(event.habit_id, []).append(deepcopy(event))
            self._store_receipt(idempotency, event_id=event.id, deleted=False)
            return event

    def list_events(self, habit_id: str) -> list[HabitEvent]:
        events = self._habit_events.get(habit_id, [])
        return deepcopy(
            sorted(
                events,
                key=lambda event: (event.occurred_at, event.created_at, event.id),
            )
        )

    def get_event(self, event_id: str) -> HabitEvent | None:
        with self._lock:
            return self._get_event(event_id)

    def _get_event(self, event_id: str) -> HabitEvent | None:
        for events in self._habit_events.values():
            for event in events:
                if event.id == event_id:
                    return deepcopy(event)
        return None

    def save_event(
        self,
        event: HabitEvent,
        *,
        expected_version: int,
        idempotency: IdempotencyRequest,
    ) -> HabitEvent | EventDeletionReceipt:
        with self._lock:
            replayed = self._replay_event_mutation(idempotency)
            if replayed is not None:
                return replayed
            events = self._habit_events.get(event.habit_id, [])
            for index, stored in enumerate(events):
                if stored.id != event.id:
                    continue
                if stored.version != expected_version:
                    raise ConflictError(ErrorCode.EVENT_CONCURRENT_UPDATE)
                saved = replace(event, version=expected_version + 1)
                events[index] = deepcopy(saved)
                self._store_receipt(idempotency, event_id=event.id, deleted=False)
                return saved
            raise ConflictError(ErrorCode.EVENT_CONCURRENT_UPDATE)

    def delete_event(
        self,
        event_id: str,
        *,
        expected_version: int,
        idempotency: IdempotencyRequest,
    ) -> EventDeletionReceipt:
        with self._lock:
            replayed = self._replay_event_mutation(idempotency)
            if isinstance(replayed, EventDeletionReceipt):
                return replayed
            for events in self._habit_events.values():
                for index, stored in enumerate(events):
                    if stored.id != event_id:
                        continue
                    if stored.version != expected_version:
                        raise ConflictError(ErrorCode.EVENT_CONCURRENT_UPDATE)
                    del events[index]
                    self._store_receipt(
                        idempotency,
                        event_id=event_id,
                        deleted=True,
                    )
                    return EventDeletionReceipt(event_id=event_id)
            raise ConflictError(ErrorCode.EVENT_CONCURRENT_UPDATE)

    def replay_review(
        self, request: ReviewIdempotencyRequest
    ) -> ExperimentReview | None:
        with self._lock:
            return self._replay_review(request)

    def _replay_review(
        self, request: ReviewIdempotencyRequest
    ) -> ExperimentReview | None:
        receipt = self._review_receipts.get((request.owner_id, request.key))
        if receipt is None:
            return None
        if receipt.request_hash != request.request_hash:
            raise ConflictError(ErrorCode.REVIEW_IDEMPOTENCY_CONFLICT)
        for reviews in self._reviews.values():
            for review in reviews:
                if review.id == receipt.review_id:
                    return replace(review, replayed=True)
        raise ConflictError(ErrorCode.REVIEW_IDEMPOTENCY_CONFLICT)

    def save_review(
        self,
        review: ExperimentReview,
        *,
        idempotency: ReviewIdempotencyRequest,
        habit: Habit | None = None,
        cadence_revision: CadenceRevision | None = None,
        lifecycle_event: LifecycleEvent | None = None,
    ) -> ExperimentReview:
        with self._lock:
            replayed = self._replay_review(idempotency)
            if replayed is not None:
                return replayed
            self._assert_owned_parent(review.habit_id, review.owner_id)
            if habit is not None:
                self._assert_current_version(habit)
            self._reviews.setdefault(review.habit_id, []).append(deepcopy(review))
            if habit is not None:
                saved = deepcopy(habit)
                saved.version += 1
                self._habits[habit.id] = saved
                habit.version = saved.version
            if cadence_revision is not None:
                self._cadences.setdefault(cadence_revision.habit_id, []).append(
                    deepcopy(cadence_revision)
                )
            if lifecycle_event is not None:
                self._events.setdefault(lifecycle_event.habit_id, []).append(
                    deepcopy(lifecycle_event)
                )
            receipt_key = (idempotency.owner_id, idempotency.key)
            self._review_receipts[receipt_key] = _ReviewIdempotencyReceipt(
                request_hash=idempotency.request_hash,
                review_id=review.id,
            )
            return review

    def list_reviews(self, habit_id: str) -> list[ExperimentReview]:
        with self._lock:
            return deepcopy(
                sorted(
                    self._reviews.get(habit_id, []),
                    key=lambda review: (review.reviewed_at, review.id),
                )
            )

    def get_review(self, review_id: str) -> ExperimentReview | None:
        with self._lock:
            for reviews in self._reviews.values():
                for review in reviews:
                    if review.id == review_id:
                        return deepcopy(review)
        return None

    def clear_review_reflection(self, review_id: str) -> ExperimentReview | None:
        with self._lock:
            for habit_id, reviews in self._reviews.items():
                for index, review in enumerate(reviews):
                    if review.id == review_id:
                        cleared = replace(review, reflection=None)
                        self._reviews[habit_id][index] = cleared
                        return deepcopy(cleared)
        return None

    def replay_reminder_mutation(
        self, request: ReminderIdempotencyRequest
    ) -> Reminder | ReminderDeletionReceipt | None:
        with self._lock:
            return self._replay_reminder_mutation(request)

    def _replay_reminder_mutation(
        self, request: ReminderIdempotencyRequest
    ) -> Reminder | ReminderDeletionReceipt | None:
        key = (request.owner_id, request.operation, request.key)
        receipt = self._reminder_receipts.get(key)
        if receipt is None:
            return None
        if receipt.request_hash != request.request_hash:
            raise ConflictError(ErrorCode.REMINDER_IDEMPOTENCY_CONFLICT)
        reminder = self._get_reminder(receipt.reminder_id)
        if receipt.deleted or reminder is None:
            return ReminderDeletionReceipt(
                reminder_id=receipt.reminder_id,
                replayed=True,
            )
        return replace(reminder, replayed=True)

    def create_reminder(
        self,
        reminder: Reminder,
        *,
        idempotency: ReminderIdempotencyRequest,
    ) -> Reminder | ReminderDeletionReceipt:
        with self._lock:
            replayed = self._replay_reminder_mutation(idempotency)
            if replayed is not None:
                return replayed
            self._assert_owned_parent(reminder.habit_id, reminder.owner_id)
            self._reminders.setdefault(reminder.habit_id, []).append(deepcopy(reminder))
            self._store_reminder_receipt(
                idempotency,
                reminder_id=reminder.id,
                deleted=False,
            )
            return reminder

    def list_reminders(self, habit_id: str) -> list[Reminder]:
        with self._lock:
            return deepcopy(
                sorted(
                    self._reminders.get(habit_id, []),
                    key=lambda reminder: (
                        reminder.local_time,
                        reminder.timezone,
                        reminder.id,
                    ),
                )
            )

    def get_reminder(self, reminder_id: str) -> Reminder | None:
        with self._lock:
            return self._get_reminder(reminder_id)

    def _get_reminder(self, reminder_id: str) -> Reminder | None:
        for reminders in self._reminders.values():
            for reminder in reminders:
                if reminder.id == reminder_id:
                    return deepcopy(reminder)
        return None

    def save_reminder(
        self,
        reminder: Reminder,
        *,
        expected_version: int,
        idempotency: ReminderIdempotencyRequest,
    ) -> Reminder | ReminderDeletionReceipt:
        with self._lock:
            replayed = self._replay_reminder_mutation(idempotency)
            if replayed is not None:
                return replayed
            reminders = self._reminders.get(reminder.habit_id, [])
            for index, stored in enumerate(reminders):
                if stored.id != reminder.id:
                    continue
                if stored.version != expected_version:
                    raise ConflictError(ErrorCode.REMINDER_CONCURRENT_UPDATE)
                saved = replace(reminder, version=expected_version + 1)
                reminders[index] = deepcopy(saved)
                self._store_reminder_receipt(
                    idempotency,
                    reminder_id=reminder.id,
                    deleted=False,
                )
                return saved
            raise ConflictError(ErrorCode.REMINDER_CONCURRENT_UPDATE)

    def delete_reminder(
        self,
        reminder_id: str,
        *,
        expected_version: int,
        idempotency: ReminderIdempotencyRequest,
    ) -> ReminderDeletionReceipt:
        with self._lock:
            replayed = self._replay_reminder_mutation(idempotency)
            if isinstance(replayed, ReminderDeletionReceipt):
                return replayed
            for reminders in self._reminders.values():
                for index, stored in enumerate(reminders):
                    if stored.id != reminder_id:
                        continue
                    if stored.version != expected_version:
                        raise ConflictError(ErrorCode.REMINDER_CONCURRENT_UPDATE)
                    del reminders[index]
                    self._store_reminder_receipt(
                        idempotency,
                        reminder_id=reminder_id,
                        deleted=True,
                    )
                    return ReminderDeletionReceipt(reminder_id=reminder_id)
            raise ConflictError(ErrorCode.REMINDER_CONCURRENT_UPDATE)

    def _store_reminder_receipt(
        self,
        request: ReminderIdempotencyRequest,
        *,
        reminder_id: str,
        deleted: bool,
    ) -> None:
        key = (request.owner_id, request.operation, request.key)
        self._reminder_receipts[key] = _ReminderIdempotencyReceipt(
            request_hash=request.request_hash,
            reminder_id=reminder_id,
            deleted=deleted,
        )

    @staticmethod
    def _receipt_key(
        request: IdempotencyRequest,
    ) -> tuple[str, EventOperation, str]:
        return (request.owner_id, request.operation, request.key)

    def _store_receipt(
        self,
        request: IdempotencyRequest,
        *,
        event_id: str,
        deleted: bool,
    ) -> None:
        self._idempotency_receipts[self._receipt_key(request)] = _IdempotencyReceipt(
            request_hash=request.request_hash,
            event_id=event_id,
            deleted=deleted,
        )

    def _assert_current_version(self, habit: Habit) -> None:
        stored = self._habits.get(habit.id)
        if stored is None or stored.version != habit.version:
            raise ConflictError(ErrorCode.HABIT_CONCURRENT_UPDATE)

    def _assert_owned_parent(self, habit_id: str, owner_id: str) -> None:
        habit = self._habits.get(habit_id)
        if habit is None or habit.owner_id != owner_id:
            raise ConflictError(ErrorCode.HABIT_CONCURRENT_UPDATE)


_SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA secure_delete = ON;

CREATE TABLE IF NOT EXISTS habits (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL,
    intention TEXT,
    start_date TEXT NOT NULL,
    end_date TEXT,
    review_date TEXT,
    smallest_completion_unit REAL NOT NULL,
    state TEXT NOT NULL,
    paused_at TEXT,
    archived_at TEXT,
    cadence_json TEXT NOT NULL,
    integration_metadata_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cadence_revisions (
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    effective_on TEXT NOT NULL,
    cadence_json TEXT NOT NULL,
    PRIMARY KEY (habit_id, effective_on)
);

CREATE TABLE IF NOT EXISTS habit_create_idempotency_receipts (
    owner_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    PRIMARY KEY (owner_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS lifecycle_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    transition TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS habit_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    quantity REAL,
    unit TEXT,
    note TEXT,
    version INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS habit_events_effective_time
ON habit_events(habit_id, occurred_at, created_at, sequence);

CREATE TABLE IF NOT EXISTS event_idempotency_receipts (
    owner_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    event_id TEXT NOT NULL,
    deleted INTEGER NOT NULL,
    PRIMARY KEY (owner_id, operation, idempotency_key)
);

CREATE TABLE IF NOT EXISTS experiment_reviews (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    energy_answer TEXT NOT NULL,
    friction_answer TEXT NOT NULL,
    decision TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    reflection TEXT
);

CREATE INDEX IF NOT EXISTS experiment_reviews_authored_time
ON experiment_reviews(habit_id, reviewed_at, sequence);

CREATE TABLE IF NOT EXISTS review_idempotency_receipts (
    owner_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    review_id TEXT NOT NULL,
    PRIMARY KEY (owner_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS reminders (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    local_time TEXT NOT NULL,
    timezone TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS reminders_wall_clock
ON reminders(habit_id, local_time, timezone, sequence);

CREATE TABLE IF NOT EXISTS reminder_idempotency_receipts (
    owner_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    reminder_id TEXT NOT NULL,
    deleted INTEGER NOT NULL,
    PRIMARY KEY (owner_id, operation, idempotency_key)
);
"""


def _cadence_json(cadence: Cadence) -> str:
    return json.dumps(
        {
            "target": cadence.target,
            "target_unit": cadence.target_unit,
            "frequency_unit": cadence.frequency_unit,
            "days_of_week": cadence.days_of_week,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _cadence_from_json(payload: str) -> Cadence:
    value = json.loads(payload)
    return Cadence(
        target=float(value["target"]),
        target_unit=str(value["target_unit"]),
        frequency_unit=str(value["frequency_unit"]),
        days_of_week=tuple(value["days_of_week"]),
    )


def _optional_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def _optional_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


class SqliteHabitRepository:
    """Durable SQLite repository owned exclusively by Habit Goblin."""

    def __init__(self, database: str | Path) -> None:
        self._lock = RLock()
        self._connection = sqlite3.connect(database, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(_SCHEMA)

    def is_ready(self) -> bool:
        """Return whether the service-owned database accepts a simple query."""
        with self._lock:
            try:
                row = self._connection.execute("SELECT 1").fetchone()
            except sqlite3.Error:
                return False
            return row is not None and row[0] == 1

    def close(self) -> None:
        """Close the underlying database connection."""
        with self._lock:
            self._connection.close()

    def __enter__(self) -> SqliteHabitRepository:
        return self

    def __exit__(
        self,
        _error_type: type[BaseException] | None,
        _error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()

    def create_habit(
        self,
        habit: Habit,
        revision: CadenceRevision,
        *,
        idempotency: HabitCreateIdempotencyRequest | None = None,
    ) -> Habit:
        try:
            with self._lock, self._connection:
                if idempotency is not None:
                    replayed = self._replay_habit_create(idempotency)
                    if replayed is not None:
                        return replayed
                self._insert_habit(habit)
                self._insert_cadence_revision(revision)
                if idempotency is not None:
                    self._insert_habit_create_receipt(idempotency, habit.id)
        except sqlite3.IntegrityError:
            if idempotency is None:
                raise
            replayed = self.replay_habit_create(idempotency)
            if replayed is None:
                raise
            return replayed
        else:
            return habit

    def replay_habit_create(
        self, request: HabitCreateIdempotencyRequest
    ) -> Habit | None:
        with self._lock:
            return self._replay_habit_create(request)

    def _replay_habit_create(
        self, request: HabitCreateIdempotencyRequest
    ) -> Habit | None:
        row = self._connection.execute(
            """
            SELECT request_hash, habit_id
            FROM habit_create_idempotency_receipts
            WHERE owner_id = ? AND idempotency_key = ?
            """,
            (request.owner_id, request.key),
        ).fetchone()
        if row is None:
            return None
        if row["request_hash"] != request.request_hash:
            raise ConflictError(ErrorCode.HABIT_IDEMPOTENCY_CONFLICT)
        habit_row = self._connection.execute(
            "SELECT * FROM habits WHERE id = ?", (row["habit_id"],)
        ).fetchone()
        return self._habit_from_row(habit_row) if habit_row is not None else None

    def _insert_habit_create_receipt(
        self, request: HabitCreateIdempotencyRequest, habit_id: str
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO habit_create_idempotency_receipts (
                owner_id, idempotency_key, request_hash, habit_id
            ) VALUES (?, ?, ?, ?)
            """,
            (request.owner_id, request.key, request.request_hash, habit_id),
        )

    def _insert_habit(self, habit: Habit) -> None:
        self._connection.execute(
            """
            INSERT INTO habits (
                id, owner_id, name, intention, start_date, end_date, review_date,
                smallest_completion_unit, state, paused_at, archived_at,
                cadence_json, integration_metadata_json, version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self._habit_values(habit),
        )

    def get_habit(self, habit_id: str) -> Habit | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM habits WHERE id = ?", (habit_id,)
            ).fetchone()
        return self._habit_from_row(row) if row is not None else None

    def list_habits(self, owner_id: str) -> list[Habit]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM habits
                WHERE owner_id = ?
                ORDER BY name COLLATE NOCASE, id
                """,
                (owner_id,),
            ).fetchall()
        return [self._habit_from_row(row) for row in rows]

    def export_owner_data(self, owner_id: str) -> OwnerDataExport:
        """Snapshot the complete SQLite graph while owner writes are excluded."""
        with self._lock, self._connection:
            self._connection.execute("BEGIN")
            return _owner_data_export(self, self.list_habits(owner_id))

    def erase_owner_data(self, owner_id: str) -> OwnerErasureReceipt:
        """Atomically erase an owner's full graph and every replay receipt."""
        count_queries = (
            "SELECT COUNT(*) FROM habits WHERE owner_id = ?",
            """
            SELECT COUNT(*) FROM cadence_revisions
            JOIN habits ON habits.id = cadence_revisions.habit_id
            WHERE habits.owner_id = ?
            """,
            """
            SELECT COUNT(*) FROM lifecycle_events
            JOIN habits ON habits.id = lifecycle_events.habit_id
            WHERE habits.owner_id = ?
            """,
            "SELECT COUNT(*) FROM habit_events WHERE owner_id = ?",
            "SELECT COUNT(*) FROM experiment_reviews WHERE owner_id = ?",
            "SELECT COUNT(*) FROM reminders WHERE owner_id = ?",
            "SELECT COUNT(*) FROM habit_create_idempotency_receipts WHERE owner_id = ?",
            "SELECT COUNT(*) FROM event_idempotency_receipts WHERE owner_id = ?",
            "SELECT COUNT(*) FROM review_idempotency_receipts WHERE owner_id = ?",
            "SELECT COUNT(*) FROM reminder_idempotency_receipts WHERE owner_id = ?",
        )
        receipt_deletes = (
            "DELETE FROM habit_create_idempotency_receipts WHERE owner_id = ?",
            "DELETE FROM event_idempotency_receipts WHERE owner_id = ?",
            "DELETE FROM review_idempotency_receipts WHERE owner_id = ?",
            "DELETE FROM reminder_idempotency_receipts WHERE owner_id = ?",
        )
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            rows_erased = sum(
                int(self._connection.execute(query, (owner_id,)).fetchone()[0])
                for query in count_queries
            )
            for query in receipt_deletes:
                self._connection.execute(query, (owner_id,))
            self._connection.execute(
                "DELETE FROM habits WHERE owner_id = ?",
                (owner_id,),
            )
        return OwnerErasureReceipt(rows_erased=rows_erased)

    def save_habit(
        self,
        habit: Habit,
        cadence_revision: CadenceRevision | None = None,
    ) -> None:
        with self._lock:
            with self._connection:
                next_version = self._update_habit(habit)
                if cadence_revision is not None:
                    self._insert_cadence_revision(cadence_revision)
            habit.version = next_version

    def _update_habit(self, habit: Habit) -> int:
        values = self._habit_values(habit)
        result = self._connection.execute(
            """
            UPDATE habits SET
                owner_id = ?, name = ?, intention = ?, start_date = ?,
                end_date = ?, review_date = ?, smallest_completion_unit = ?,
                state = ?, paused_at = ?, archived_at = ?, cadence_json = ?,
                integration_metadata_json = ?, version = version + 1
            WHERE id = ? AND version = ?
            """,
            (*values[1:-1], values[0], values[-1]),
        )
        if result.rowcount != 1:
            raise ConflictError(ErrorCode.HABIT_CONCURRENT_UPDATE)
        return habit.version + 1

    def _insert_cadence_revision(self, revision: CadenceRevision) -> None:
        self._connection.execute(
            """
            INSERT INTO cadence_revisions (habit_id, effective_on, cadence_json)
            VALUES (?, ?, ?)
            """,
            (
                revision.habit_id,
                revision.effective_on.isoformat(),
                _cadence_json(revision.cadence),
            ),
        )

    def save_transition(self, habit: Habit, event: LifecycleEvent) -> None:
        with self._lock:
            with self._connection:
                next_version = self._update_habit(habit)
                self._insert_lifecycle_event(event)
            habit.version = next_version

    def cadence_history(self, habit_id: str) -> list[CadenceRevision]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT effective_on, cadence_json
                FROM cadence_revisions
                WHERE habit_id = ?
                ORDER BY effective_on
                """,
                (habit_id,),
            ).fetchall()
        return [
            CadenceRevision(
                habit_id=habit_id,
                effective_on=date.fromisoformat(row["effective_on"]),
                cadence=_cadence_from_json(row["cadence_json"]),
            )
            for row in rows
        ]

    def _insert_lifecycle_event(self, event: LifecycleEvent) -> None:
        self._connection.execute(
            """
            INSERT INTO lifecycle_events (id, habit_id, transition, occurred_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                event.id,
                event.habit_id,
                event.transition.value,
                event.occurred_at.astimezone(UTC).isoformat(),
            ),
        )

    def lifecycle_history(self, habit_id: str) -> list[LifecycleEvent]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, transition, occurred_at
                FROM lifecycle_events
                WHERE habit_id = ?
                ORDER BY occurred_at, sequence
                """,
                (habit_id,),
            ).fetchall()
        events = [
            LifecycleEvent(
                id=row["id"],
                habit_id=habit_id,
                transition=Transition(row["transition"]),
                occurred_at=datetime.fromisoformat(row["occurred_at"]),
            )
            for row in rows
        ]
        return events

    def replay_event_mutation(
        self, request: IdempotencyRequest
    ) -> HabitEvent | EventDeletionReceipt | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT request_hash, event_id, deleted
                FROM event_idempotency_receipts
                WHERE owner_id = ? AND operation = ? AND idempotency_key = ?
                """,
                (request.owner_id, request.operation.value, request.key),
            ).fetchone()
            if row is None:
                return None
            if row["request_hash"] != request.request_hash:
                raise ConflictError(ErrorCode.EVENT_IDEMPOTENCY_CONFLICT)
            event = self._get_event(str(row["event_id"]))
            if bool(row["deleted"]) or event is None:
                return EventDeletionReceipt(
                    event_id=str(row["event_id"]),
                    replayed=True,
                )
            return replace(event, replayed=True)

    def create_event(
        self,
        event: HabitEvent,
        *,
        idempotency: IdempotencyRequest,
    ) -> HabitEvent | EventDeletionReceipt:
        try:
            with self._lock, self._connection:
                self._insert_receipt(idempotency, event_id=event.id, deleted=False)
                self._connection.execute(
                    """
                INSERT INTO habit_events (
                    id, owner_id, habit_id, kind, occurred_at, created_at,
                    quantity, unit, note, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        event.id,
                        event.owner_id,
                        event.habit_id,
                        event.kind.value,
                        event.occurred_at.isoformat(),
                        event.created_at.isoformat(),
                        event.quantity,
                        event.unit,
                        event.note,
                        event.version,
                    ),
                )
        except sqlite3.IntegrityError as error:
            return self._replay_after_integrity_error(idempotency, error)
        return event

    def list_events(self, habit_id: str) -> list[HabitEvent]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, owner_id, kind, occurred_at, created_at,
                       quantity, unit, note, version
                FROM habit_events
                WHERE habit_id = ?
                ORDER BY occurred_at, created_at, sequence
                """,
                (habit_id,),
            ).fetchall()
        return [self._event_from_row(row=row, habit_id=habit_id) for row in rows]

    def get_event(self, event_id: str) -> HabitEvent | None:
        with self._lock:
            return self._get_event(event_id)

    def _get_event(self, event_id: str) -> HabitEvent | None:
        row = self._connection.execute(
            """
                SELECT id, owner_id, habit_id, kind, occurred_at, created_at,
                       quantity, unit, note, version
                FROM habit_events
                WHERE id = ?
                """,
            (event_id,),
        ).fetchone()
        if row is None:
            return None
        return self._event_from_row(row=row, habit_id=row["habit_id"])

    def save_event(
        self,
        event: HabitEvent,
        *,
        expected_version: int,
        idempotency: IdempotencyRequest,
    ) -> HabitEvent | EventDeletionReceipt:
        try:
            with self._lock, self._connection:
                self._insert_receipt(idempotency, event_id=event.id, deleted=False)
                result = self._connection.execute(
                    """
                UPDATE habit_events SET
                    kind = ?, occurred_at = ?, quantity = ?, unit = ?, note = ?,
                    version = version + 1
                WHERE id = ? AND habit_id = ? AND version = ?
                """,
                    (
                        event.kind.value,
                        event.occurred_at.isoformat(),
                        event.quantity,
                        event.unit,
                        event.note,
                        event.id,
                        event.habit_id,
                        expected_version,
                    ),
                )
                if result.rowcount != 1:
                    raise ConflictError(ErrorCode.EVENT_CONCURRENT_UPDATE)
        except sqlite3.IntegrityError as error:
            return self._replay_after_integrity_error(idempotency, error)
        return replace(event, version=expected_version + 1)

    def delete_event(
        self,
        event_id: str,
        *,
        expected_version: int,
        idempotency: IdempotencyRequest,
    ) -> EventDeletionReceipt:
        try:
            with self._lock, self._connection:
                self._insert_receipt(idempotency, event_id=event_id, deleted=True)
                result = self._connection.execute(
                    "DELETE FROM habit_events WHERE id = ? AND version = ?",
                    (event_id, expected_version),
                )
                if result.rowcount != 1:
                    raise ConflictError(ErrorCode.EVENT_CONCURRENT_UPDATE)
        except sqlite3.IntegrityError as error:
            replayed = self._replay_after_integrity_error(idempotency, error)
            if isinstance(replayed, EventDeletionReceipt):
                return replayed
            raise ConflictError(ErrorCode.EVENT_IDEMPOTENCY_CONFLICT) from error
        return EventDeletionReceipt(event_id=event_id)

    def replay_review(
        self, request: ReviewIdempotencyRequest
    ) -> ExperimentReview | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT request_hash, review_id
                FROM review_idempotency_receipts
                WHERE owner_id = ? AND idempotency_key = ?
                """,
                (request.owner_id, request.key),
            ).fetchone()
            if row is None:
                return None
            if row["request_hash"] != request.request_hash:
                raise ConflictError(ErrorCode.REVIEW_IDEMPOTENCY_CONFLICT)
            review = self._get_review(str(row["review_id"]))
            if review is None:
                raise ConflictError(ErrorCode.REVIEW_IDEMPOTENCY_CONFLICT)
            return replace(review, replayed=True)

    def save_review(
        self,
        review: ExperimentReview,
        *,
        idempotency: ReviewIdempotencyRequest,
        habit: Habit | None = None,
        cadence_revision: CadenceRevision | None = None,
        lifecycle_event: LifecycleEvent | None = None,
    ) -> ExperimentReview:
        next_version: int | None = None
        try:
            with self._lock, self._connection:
                self._insert_review_receipt(idempotency, review.id)
                self._insert_review(review)
                if habit is not None:
                    next_version = self._update_habit(habit)
                if cadence_revision is not None:
                    self._insert_cadence_revision(cadence_revision)
                if lifecycle_event is not None:
                    self._insert_lifecycle_event(lifecycle_event)
        except sqlite3.IntegrityError:
            replayed = self.replay_review(idempotency)
            if replayed is None:
                raise
            return replayed
        if habit is not None and next_version is not None:
            habit.version = next_version
        return review

    def _insert_review_receipt(
        self,
        request: ReviewIdempotencyRequest,
        review_id: str,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO review_idempotency_receipts (
                owner_id, idempotency_key, request_hash, review_id
            ) VALUES (?, ?, ?, ?)
            """,
            (request.owner_id, request.key, request.request_hash, review_id),
        )

    def _insert_review(self, review: ExperimentReview) -> None:
        self._connection.execute(
            """
            INSERT INTO experiment_reviews (
                id, owner_id, habit_id, energy_answer, friction_answer,
                decision, reviewed_at, reflection
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                review.id,
                review.owner_id,
                review.habit_id,
                review.energy_answer,
                review.friction_answer,
                review.decision.value,
                review.reviewed_at.isoformat(),
                review.reflection,
            ),
        )

    def list_reviews(self, habit_id: str) -> list[ExperimentReview]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, owner_id, habit_id, energy_answer, friction_answer,
                       decision, reviewed_at, reflection
                FROM experiment_reviews
                WHERE habit_id = ?
                ORDER BY reviewed_at, sequence
                """,
                (habit_id,),
            ).fetchall()
        return [self._review_from_row(row) for row in rows]

    def get_review(self, review_id: str) -> ExperimentReview | None:
        with self._lock:
            return self._get_review(review_id)

    def clear_review_reflection(self, review_id: str) -> ExperimentReview | None:
        with self._lock, self._connection:
            result = self._connection.execute(
                "UPDATE experiment_reviews SET reflection = NULL WHERE id = ?",
                (review_id,),
            )
            if result.rowcount != 1:
                return None
            return self._get_review(review_id)

    def _get_review(self, review_id: str) -> ExperimentReview | None:
        row = self._connection.execute(
            """
            SELECT id, owner_id, habit_id, energy_answer, friction_answer,
                   decision, reviewed_at, reflection
            FROM experiment_reviews
            WHERE id = ?
            """,
            (review_id,),
        ).fetchone()
        return self._review_from_row(row) if row is not None else None

    @staticmethod
    def _review_from_row(row: sqlite3.Row) -> ExperimentReview:
        return ExperimentReview(
            id=row["id"],
            owner_id=row["owner_id"],
            habit_id=row["habit_id"],
            energy_answer=row["energy_answer"],
            friction_answer=row["friction_answer"],
            decision=ReviewDecision(row["decision"]),
            reviewed_at=datetime.fromisoformat(row["reviewed_at"]),
            reflection=row["reflection"],
        )

    def replay_reminder_mutation(
        self, request: ReminderIdempotencyRequest
    ) -> Reminder | ReminderDeletionReceipt | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT request_hash, reminder_id, deleted
                FROM reminder_idempotency_receipts
                WHERE owner_id = ? AND operation = ? AND idempotency_key = ?
                """,
                (request.owner_id, request.operation.value, request.key),
            ).fetchone()
            if row is None:
                return None
            if row["request_hash"] != request.request_hash:
                raise ConflictError(ErrorCode.REMINDER_IDEMPOTENCY_CONFLICT)
            reminder = self._get_reminder(str(row["reminder_id"]))
            if bool(row["deleted"]) or reminder is None:
                return ReminderDeletionReceipt(
                    reminder_id=str(row["reminder_id"]),
                    replayed=True,
                )
            return replace(reminder, replayed=True)

    def create_reminder(
        self,
        reminder: Reminder,
        *,
        idempotency: ReminderIdempotencyRequest,
    ) -> Reminder | ReminderDeletionReceipt:
        try:
            with self._lock, self._connection:
                self._insert_reminder_receipt(
                    idempotency,
                    reminder_id=reminder.id,
                    deleted=False,
                )
                self._connection.execute(
                    """
                    INSERT INTO reminders (
                        id, owner_id, habit_id, local_time, timezone, version
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        reminder.id,
                        reminder.owner_id,
                        reminder.habit_id,
                        reminder.local_time.isoformat(),
                        reminder.timezone,
                        reminder.version,
                    ),
                )
        except sqlite3.IntegrityError as error:
            return self._replay_reminder_after_integrity_error(idempotency, error)
        return reminder

    def list_reminders(self, habit_id: str) -> list[Reminder]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, owner_id, habit_id, local_time, timezone, version
                FROM reminders
                WHERE habit_id = ?
                ORDER BY local_time, timezone, sequence
                """,
                (habit_id,),
            ).fetchall()
        return [self._reminder_from_row(row) for row in rows]

    def get_reminder(self, reminder_id: str) -> Reminder | None:
        with self._lock:
            return self._get_reminder(reminder_id)

    def _get_reminder(self, reminder_id: str) -> Reminder | None:
        row = self._connection.execute(
            """
            SELECT id, owner_id, habit_id, local_time, timezone, version
            FROM reminders
            WHERE id = ?
            """,
            (reminder_id,),
        ).fetchone()
        return self._reminder_from_row(row) if row is not None else None

    def save_reminder(
        self,
        reminder: Reminder,
        *,
        expected_version: int,
        idempotency: ReminderIdempotencyRequest,
    ) -> Reminder | ReminderDeletionReceipt:
        try:
            with self._lock, self._connection:
                self._insert_reminder_receipt(
                    idempotency,
                    reminder_id=reminder.id,
                    deleted=False,
                )
                result = self._connection.execute(
                    """
                    UPDATE reminders SET
                        local_time = ?, timezone = ?, version = version + 1
                    WHERE id = ? AND habit_id = ? AND version = ?
                    """,
                    (
                        reminder.local_time.isoformat(),
                        reminder.timezone,
                        reminder.id,
                        reminder.habit_id,
                        expected_version,
                    ),
                )
                if result.rowcount != 1:
                    raise ConflictError(ErrorCode.REMINDER_CONCURRENT_UPDATE)
        except sqlite3.IntegrityError as error:
            return self._replay_reminder_after_integrity_error(idempotency, error)
        return replace(reminder, version=expected_version + 1)

    def delete_reminder(
        self,
        reminder_id: str,
        *,
        expected_version: int,
        idempotency: ReminderIdempotencyRequest,
    ) -> ReminderDeletionReceipt:
        try:
            with self._lock, self._connection:
                self._insert_reminder_receipt(
                    idempotency,
                    reminder_id=reminder_id,
                    deleted=True,
                )
                result = self._connection.execute(
                    "DELETE FROM reminders WHERE id = ? AND version = ?",
                    (reminder_id, expected_version),
                )
                if result.rowcount != 1:
                    raise ConflictError(ErrorCode.REMINDER_CONCURRENT_UPDATE)
        except sqlite3.IntegrityError as error:
            replayed = self._replay_reminder_after_integrity_error(
                idempotency,
                error,
            )
            if isinstance(replayed, ReminderDeletionReceipt):
                return replayed
            raise ConflictError(ErrorCode.REMINDER_IDEMPOTENCY_CONFLICT) from error
        return ReminderDeletionReceipt(reminder_id=reminder_id)

    def _insert_reminder_receipt(
        self,
        request: ReminderIdempotencyRequest,
        *,
        reminder_id: str,
        deleted: bool,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO reminder_idempotency_receipts (
                owner_id, operation, idempotency_key,
                request_hash, reminder_id, deleted
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                request.owner_id,
                request.operation.value,
                request.key,
                request.request_hash,
                reminder_id,
                int(deleted),
            ),
        )

    def _replay_reminder_after_integrity_error(
        self,
        request: ReminderIdempotencyRequest,
        error: sqlite3.IntegrityError,
    ) -> Reminder | ReminderDeletionReceipt:
        replayed = self.replay_reminder_mutation(request)
        if replayed is None:
            raise error
        return replayed

    @staticmethod
    def _reminder_from_row(row: sqlite3.Row) -> Reminder:
        return Reminder(
            id=row["id"],
            owner_id=row["owner_id"],
            habit_id=row["habit_id"],
            local_time=time.fromisoformat(row["local_time"]),
            timezone=row["timezone"],
            version=int(row["version"]),
        )

    def _insert_receipt(
        self,
        request: IdempotencyRequest,
        *,
        event_id: str,
        deleted: bool,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO event_idempotency_receipts (
                owner_id, operation, idempotency_key, request_hash, event_id, deleted
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                request.owner_id,
                request.operation.value,
                request.key,
                request.request_hash,
                event_id,
                int(deleted),
            ),
        )

    def _replay_after_integrity_error(
        self,
        request: IdempotencyRequest,
        error: sqlite3.IntegrityError,
    ) -> HabitEvent | EventDeletionReceipt:
        replayed = self.replay_event_mutation(request)
        if replayed is None:
            raise error
        return replayed

    @staticmethod
    def _event_from_row(*, row: sqlite3.Row, habit_id: str) -> HabitEvent:
        quantity = row["quantity"]
        return HabitEvent(
            id=row["id"],
            owner_id=row["owner_id"],
            habit_id=habit_id,
            kind=EventKind(row["kind"]),
            occurred_at=datetime.fromisoformat(row["occurred_at"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            quantity=float(quantity) if quantity is not None else None,
            unit=row["unit"],
            note=row["note"],
            version=int(row["version"]),
        )

    @staticmethod
    def _habit_values(habit: Habit) -> tuple[object, ...]:
        return (
            habit.id,
            habit.owner_id,
            habit.name,
            habit.intention,
            habit.start_date.isoformat(),
            habit.end_date.isoformat() if habit.end_date is not None else None,
            habit.review_date.isoformat() if habit.review_date is not None else None,
            habit.smallest_completion_unit,
            habit.state.value,
            habit.paused_at.isoformat() if habit.paused_at is not None else None,
            habit.archived_at.isoformat() if habit.archived_at is not None else None,
            _cadence_json(habit.cadence),
            json.dumps(habit.integration_metadata, sort_keys=True),
            habit.version,
        )

    @staticmethod
    def _habit_from_row(row: sqlite3.Row) -> Habit:
        metadata = json.loads(row["integration_metadata_json"])
        return Habit(
            id=row["id"],
            owner_id=row["owner_id"],
            name=row["name"],
            intention=row["intention"],
            start_date=date.fromisoformat(row["start_date"]),
            end_date=_optional_date(row["end_date"]),
            review_date=_optional_date(row["review_date"]),
            smallest_completion_unit=float(row["smallest_completion_unit"]),
            state=HabitState(row["state"]),
            paused_at=_optional_datetime(row["paused_at"]),
            archived_at=_optional_datetime(row["archived_at"]),
            cadence=_cadence_from_json(row["cadence_json"]),
            integration_metadata={
                str(key): str(value) for key, value in metadata.items()
            },
            version=int(row["version"]),
        )
