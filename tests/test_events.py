"""Domain tests for effective-time Habit observations."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from habit_goblin.domain import Cadence, EventKind, EventPatch, HabitEvent, UnsetType
from habit_goblin.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService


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
