"""Domain tests for effective-time Habit observations."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from habit_goblin.domain import (
    Cadence,
    EventDeletionReceipt,
    EventKind,
    EventOperation,
    EventPatch,
    HabitEvent,
    IdempotencyRequest,
    UnsetType,
)
from habit_goblin.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService


class _StaleEventReadRepository(InMemoryHabitRepository):
    """Serve one stale snapshot to reproduce a queued correction race."""

    stale_event: HabitEvent | None = None

    def get_event(self, event_id: str) -> HabitEvent | None:
        if self.stale_event is not None and self.stale_event.id == event_id:
            stale = self.stale_event
            self.stale_event = None
            return stale
        return super().get_event(event_id)


class _DeleteRaceRepository(InMemoryHabitRepository):
    """Commit an identical delete between replay and ownership checks."""

    def __init__(self) -> None:
        super().__init__()
        self._race_event_id: str | None = None
        self._race_expected_version = 0
        self._race_request: IdempotencyRequest | None = None

    def arm_delete_race(self, event_id: str, *, expected_version: int) -> None:
        self._race_event_id = event_id
        self._race_expected_version = expected_version

    def replay_event_mutation(
        self, request: IdempotencyRequest
    ) -> HabitEvent | EventDeletionReceipt | None:
        if (
            self._race_event_id is not None
            and request.operation is EventOperation.DELETE
            and self._race_request is None
        ):
            self._race_request = request
        return super().replay_event_mutation(request)

    def get_event(self, event_id: str) -> HabitEvent | None:
        if event_id == self._race_event_id and self._race_request is not None:
            race_request = self._race_request
            self._race_event_id = None
            self._race_request = None
            super().delete_event(
                event_id,
                expected_version=self._race_expected_version,
                idempotency=race_request,
            )
            return None
        return super().get_event(event_id)


class _UpdateRaceRepository(InMemoryHabitRepository):
    """Commit an identical update between replay and version checks."""

    def __init__(self) -> None:
        super().__init__()
        self._race_event: HabitEvent | None = None
        self._race_request: IdempotencyRequest | None = None

    def arm_update_race(self, event: HabitEvent) -> None:
        self._race_event = event

    def replay_event_mutation(
        self, request: IdempotencyRequest
    ) -> HabitEvent | EventDeletionReceipt | None:
        if (
            self._race_event is not None
            and request.operation is EventOperation.UPDATE
            and self._race_request is None
        ):
            self._race_request = request
        return super().replay_event_mutation(request)

    def get_event(self, event_id: str) -> HabitEvent | None:
        if self._race_event is not None and self._race_event.id == event_id:
            race_event = self._race_event
            race_request = self._race_request
            self._race_event = None
            self._race_request = None
            if race_request is not None:
                super().save_event(
                    race_event,
                    expected_version=race_event.version,
                    idempotency=race_request,
                )
        return super().get_event(event_id)


@pytest.mark.parametrize(
    "kind",
    [
        EventKind.COMPLETION,
        EventKind.PARTIAL,
        EventKind.INTENTIONAL_REST,
        EventKind.SKIP,
        EventKind.MISS,
    ],
)
def test_all_observation_kinds_are_first_class(kind: EventKind) -> None:
    """Represent every explicit observation without fabricating an event."""
    event = HabitEvent(
        id="event-1",
        owner_id="owner-a",
        habit_id="habit-1",
        kind=kind,
        occurred_at=datetime(2026, 12, 9, 8, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 18, tzinfo=UTC),
    )

    assert event.kind is kind


def test_event_effective_and_creation_times_are_normalized_to_utc() -> None:
    """Preserve the two instants while giving persistence one canonical form."""
    pacific = timezone(timedelta(hours=-8))
    event = HabitEvent(
        id="event-1",
        owner_id="owner-a",
        habit_id="habit-1",
        kind=EventKind.COMPLETION,
        occurred_at=datetime(2026, 12, 9, 8, tzinfo=pacific),
        created_at=datetime(2026, 12, 10, 10, tzinfo=pacific),
        quantity=10,
        unit="minutes",
    )

    assert event.occurred_at.tzinfo is UTC
    assert event.created_at.tzinfo is UTC
    assert event.occurred_at == datetime(2026, 12, 9, 16, tzinfo=UTC)
    assert event.created_at == datetime(2026, 12, 10, 18, tzinfo=UTC)


@pytest.mark.parametrize(
    ("occurred_at", "created_at"),
    [
        (
            datetime(2026, 12, 9, 8),
            datetime(2026, 12, 10, 18, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 9, 8, tzinfo=UTC),
            datetime(2026, 12, 10, 18),
        ),
    ],
)
def test_event_rejects_ambiguous_timestamps(
    occurred_at: datetime,
    created_at: datetime,
) -> None:
    """Reject naive instants before an event reaches persistence."""
    with pytest.raises(ValidationError, match="event_timestamp_invalid"):
        HabitEvent(
            id="event-1",
            owner_id="owner-a",
            habit_id="habit-1",
            kind=EventKind.COMPLETION,
            occurred_at=occurred_at,
            created_at=created_at,
        )


@pytest.mark.parametrize("quantity", [0, -1, float("nan"), float("inf")])
def test_event_rejects_invalid_quantities(quantity: float) -> None:
    """Accept only finite positive observations."""
    with pytest.raises(ValidationError, match="event_quantity_invalid"):
        HabitEvent(
            id="event-1",
            owner_id="owner-a",
            habit_id="habit-1",
            kind=EventKind.PARTIAL,
            occurred_at=datetime(2026, 12, 9, 8, tzinfo=UTC),
            created_at=datetime(2026, 12, 10, 18, tzinfo=UTC),
            quantity=quantity,
            unit="minutes",
        )


@pytest.mark.parametrize(
    ("quantity", "unit"),
    [(1, None), (1, " "), (None, "minutes")],
)
def test_event_requires_quantity_and_unit_together(
    quantity: float | None,
    unit: str | None,
) -> None:
    """Reject incomplete measurement pairs atomically."""
    with pytest.raises(ValidationError, match="event_measurement_invalid"):
        HabitEvent(
            id="event-1",
            owner_id="owner-a",
            habit_id="habit-1",
            kind=EventKind.COMPLETION,
            occurred_at=datetime(2026, 12, 9, 8, tzinfo=UTC),
            created_at=datetime(2026, 12, 10, 18, tzinfo=UTC),
            quantity=quantity,
            unit=unit,
        )


def test_event_patch_distinguishes_omitted_fields_from_note_clear() -> None:
    """Support correction and explicit sensitive-note deletion."""
    omitted = EventPatch()
    cleared = EventPatch(note=None)

    assert isinstance(omitted.note, UnsetType)
    assert cleared.note is None


def test_service_creates_and_lists_events_in_effective_order() -> None:
    """Keep observation access owner-scoped and ordered by effective instant."""
    service = HabitService(InMemoryHabitRepository())
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    later = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.PARTIAL,
        occurred_at=datetime(2026, 12, 10, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 19, tzinfo=UTC),
        quantity=5,
        unit="minutes",
        note="Tired but present",
        idempotency_key="create-later",
    )
    earlier = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.COMPLETION,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
        quantity=10,
        unit="minutes",
        idempotency_key="create-earlier",
    )

    assert service.list_events(owner_id="owner-a", habit_id=habit.id) == [
        earlier,
        later,
    ]
    with pytest.raises(ForbiddenError, match="habit_forbidden"):
        service.list_events(owner_id="owner-b", habit_id=habit.id)


def test_service_corrects_event_without_rewriting_creation_time() -> None:
    """Correct mutable observation facts while preserving audit identity."""
    service = HabitService(InMemoryHabitRepository())
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    created_at = datetime(2026, 12, 10, 20, tzinfo=UTC)
    created = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.PARTIAL,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=created_at,
        quantity=5,
        unit="minutes",
        note="Sensitive first note",
        idempotency_key="create-correctable",
    )

    with pytest.raises(ForbiddenError, match="habit_forbidden"):
        service.update_event(
            owner_id="owner-b",
            habit_id=habit.id,
            event_id=created.id,
            expected_version=0,
            patch=EventPatch(note="Cross-owner overwrite"),
            idempotency_key="cross-owner-update",
        )

    corrected = service.update_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        patch=EventPatch(
            kind=EventKind.COMPLETION,
            occurred_at=datetime(2026, 12, 9, 19, tzinfo=UTC),
            quantity=10,
            note=None,
        ),
        idempotency_key="correct-event",
    )

    assert corrected.id == created.id
    assert corrected.created_at == created_at
    assert corrected.kind is EventKind.COMPLETION
    assert corrected.quantity == 10
    assert corrected.unit == "minutes"
    assert corrected.note is None
    assert corrected.version == 1
    assert service.list_events(owner_id="owner-a", habit_id=habit.id) == [corrected]


def test_event_correction_rejects_stale_version_atomically() -> None:
    """Prevent one correction from silently overwriting another."""
    service = HabitService(InMemoryHabitRepository())
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    created = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.PARTIAL,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
        idempotency_key="create-stale-test",
    )
    current = service.update_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        patch=EventPatch(note="Current note"),
        idempotency_key="current-update",
    )

    with pytest.raises(ConflictError, match="event_concurrent_update"):
        service.update_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=created.id,
            expected_version=0,
            patch=EventPatch(note="Stale note"),
            idempotency_key="stale-update",
        )

    assert service.list_events(owner_id="owner-a", habit_id=habit.id) == [current]


def test_event_correction_rejects_a_snapshot_older_than_expected_version() -> None:
    """Never build a queued correction from fields loaded before its version."""
    repository = _StaleEventReadRepository()
    service = HabitService(repository)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    created = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.PARTIAL,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
        note="Original note",
        idempotency_key="create-queued-correction",
    )
    current = service.update_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        patch=EventPatch(note="Current note"),
        idempotency_key="first-queued-correction",
    )
    repository.stale_event = created

    with pytest.raises(ConflictError, match="event_concurrent_update"):
        service.update_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=created.id,
            expected_version=1,
            patch=EventPatch(kind=EventKind.COMPLETION),
            idempotency_key="second-queued-correction",
        )

    assert repository.get_event(created.id) == current


def test_event_update_replays_when_an_identical_request_wins_the_race() -> None:
    """Recover the result if an identical update lands before version checking."""
    repository = _UpdateRaceRepository()
    service = HabitService(repository)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    created = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.PARTIAL,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
        note="Original note",
        idempotency_key="create-update-race",
    )
    repository.arm_update_race(replace(created, note="Winner note"))

    replayed = service.update_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        patch=EventPatch(note="Winner note"),
        idempotency_key="update-race",
    )

    assert replayed.note == "Winner note"
    assert replayed.version == 1
    assert replayed.replayed


def test_service_deletes_only_an_owned_event_at_the_expected_version() -> None:
    """Delete a real observation without fabricating replacement history."""
    service = HabitService(InMemoryHabitRepository())
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    created = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.SKIP,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
        note="Sensitive delete note",
        idempotency_key="create-delete-test",
    )

    service.delete_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        idempotency_key="delete-event",
    )

    assert not service.list_events(owner_id="owner-a", habit_id=habit.id)
    with pytest.raises(NotFoundError, match="event_not_found"):
        service.delete_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=created.id,
            expected_version=0,
            idempotency_key="delete-missing-event",
        )


def test_event_idempotency_replays_current_record_and_rejects_changed_payload() -> None:
    """Scope receipts by owner and operation without storing payload copies."""
    service = HabitService(InMemoryHabitRepository())
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )

    def create(note: str) -> HabitEvent:
        return service.create_event(
            owner_id="owner-a",
            habit_id=habit.id,
            kind=EventKind.PARTIAL,
            occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
            quantity=5,
            unit="minutes",
            note=note,
            idempotency_key="event-request-1",
        )

    created = create("Sensitive note")
    replayed = create("Sensitive note")

    assert replayed.id == created.id
    assert replayed.replayed
    with pytest.raises(ConflictError, match="event_idempotency_conflict"):
        create("Changed note")

    corrected = service.update_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        patch=EventPatch(note=None),
        idempotency_key="event-request-1",
    )
    current = service.update_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=1,
        patch=EventPatch(kind=EventKind.COMPLETION),
        idempotency_key="event-request-2",
    )
    correction_replay = service.update_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        patch=EventPatch(note=None),
        idempotency_key="event-request-1",
    )

    assert corrected.version == 1
    assert correction_replay.id == current.id
    assert correction_replay.version == 2
    assert correction_replay.replayed


def test_event_delete_idempotency_replays_durable_deletion_receipt() -> None:
    """Return a deletion receipt after the event no longer exists."""
    service = HabitService(InMemoryHabitRepository())
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    created = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.SKIP,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
        idempotency_key="create-skip",
    )

    deleted = service.delete_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        idempotency_key="delete-skip",
    )
    replayed = service.delete_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        idempotency_key="delete-skip",
    )

    assert deleted.deleted
    assert not deleted.replayed
    assert replayed.event_id == created.id
    assert replayed.deleted
    assert replayed.replayed
    with pytest.raises(ConflictError, match="event_idempotency_conflict"):
        service.delete_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=created.id,
            expected_version=99,
            idempotency_key="delete-skip",
        )


def test_event_delete_replays_when_an_identical_request_wins_the_race() -> None:
    """Recover the receipt if deletion lands during the ownership check."""
    repository = _DeleteRaceRepository()
    service = HabitService(repository)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    created = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.SKIP,
        occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
        idempotency_key="create-delete-race",
    )
    repository.arm_delete_race(created.id, expected_version=0)

    replayed = service.delete_event(
        owner_id="owner-a",
        habit_id=habit.id,
        event_id=created.id,
        expected_version=0,
        idempotency_key="delete-race",
    )

    assert replayed == EventDeletionReceipt(event_id=created.id, replayed=True)
    assert not service.list_events(owner_id="owner-a", habit_id=habit.id)


def test_event_mutation_requires_a_bounded_idempotency_key() -> None:
    """Reject keys that cannot safely participate in durable receipt lookup."""
    service = HabitService(InMemoryHabitRepository())
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )

    with pytest.raises(ValidationError, match="event_idempotency_key_invalid"):
        service.create_event(
            owner_id="owner-a",
            habit_id=habit.id,
            kind=EventKind.COMPLETION,
            occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
            idempotency_key=" ",
        )
