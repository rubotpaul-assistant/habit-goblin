"""Persistence compatibility tests for the service-owned SQLite repository."""

import sqlite3
from datetime import UTC, date, datetime, time
from pathlib import Path
from threading import Barrier, Event, Thread

import pytest

from habit_goblin.domain import (
    Cadence,
    EventKind,
    EventPatch,
    Habit,
    HabitPatch,
    HabitState,
    LifecycleEvent,
    OwnerDataExport,
    ReviewDecision,
    Transition,
)
from habit_goblin.errors import ConflictError
from habit_goblin.repository import SqliteHabitRepository
from habit_goblin.service import HabitService


def _service(database: Path) -> tuple[HabitService, SqliteHabitRepository]:
    repository = SqliteHabitRepository(database)
    return HabitService(repository), repository


def test_habit_history_survives_repository_restart(tmp_path: Path) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    service, repository = _service(database)
    habit = service.create_habit(
        owner_id="adepthood:user:42",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
    )
    service.patch_habit(
        owner_id=habit.owner_id,
        habit_id=habit.id,
        patch=HabitPatch(
            cadence=Cadence.weekly(
                target=3,
                target_unit="sessions",
                days_of_week=("Mon", "Wed", "Fri"),
            ),
            cadence_effective_on=date(2026, 12, 16),
        ),
        today=date(2026, 12, 9),
    )
    service.transition_habit(
        owner_id=habit.owner_id,
        habit_id=habit.id,
        transition=Transition.PAUSE,
        now=datetime(2026, 12, 9, 18, tzinfo=UTC),
    )
    repository.close()

    restarted, restarted_repository = _service(database)
    loaded = restarted.get_habit(owner_id=habit.owner_id, habit_id=habit.id)

    assert loaded.name == "Morning walk"
    assert loaded.state.value == "paused"
    assert (
        len(restarted.cadence_history(owner_id=habit.owner_id, habit_id=habit.id)) == 2
    )
    assert (
        len(restarted.lifecycle_history(owner_id=habit.owner_id, habit_id=habit.id))
        == 1
    )
    restarted_repository.close()


def test_owner_export_survives_sqlite_restart_with_private_children(
    tmp_path: Path,
) -> None:
    """Read a complete owner snapshot from service-owned durable storage."""
    database = tmp_path / "habit-goblin.sqlite3"
    service, repository = _service(database)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
    )
    event = service.create_event(
        owner_id="owner-a",
        habit_id=habit.id,
        kind=EventKind.COMPLETION,
        occurred_at=datetime(2026, 12, 9, 20, tzinfo=UTC),
        created_at=datetime(2026, 12, 9, 20, 1, tzinfo=UTC),
        quantity=None,
        unit=None,
        note="portable private note",
        idempotency_key="export-event",
    )
    review = service.review_experiment(
        owner_id="owner-a",
        habit_id=habit.id,
        energy_answer="steady",
        friction_answer="manageable",
        decision=ReviewDecision.KEEP,
        reviewed_at=datetime(2026, 12, 9, 20, 2, tzinfo=UTC),
        today=date(2026, 12, 9),
        reflection="portable private reflection",
        idempotency_key="export-review",
    )
    reminder = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit.id,
        local_time=time(7, 30),
        timezone="America/Los_Angeles",
        idempotency_key="export-reminder",
    )
    repository.close()

    restarted, restarted_repository = _service(database)
    exported = restarted.export_owner_data(owner_id="owner-a")

    assert len(exported.habits) == 1
    record = exported.habits[0]
    assert record.habit.id == habit.id
    assert record.events == (event,)
    assert record.reviews == (review,)
    assert record.reminders == (reminder,)
    assert not restarted.export_owner_data(owner_id="owner-b").habits
    restarted_repository.close()


def test_owner_export_is_one_snapshot_across_sqlite_connections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep a concurrent writer out until every export collection is read."""
    database = tmp_path / "habit-goblin.sqlite3"
    reader, reader_repository = _service(database)
    writer, writer_repository = _service(database)
    habit = reader.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
    )
    habit_read = Event()
    writer_started = Event()
    continue_export = Event()
    original_list_habits = reader_repository.list_habits
    exports: list[OwnerDataExport] = []

    def observed_list_habits(owner_id: str) -> list[Habit]:
        habits = original_list_habits(owner_id)
        habit_read.set()
        assert continue_export.wait(timeout=5)
        return habits

    monkeypatch.setattr(reader_repository, "list_habits", observed_list_habits)

    def export() -> None:
        exports.append(reader.export_owner_data(owner_id="owner-a"))

    def revise() -> None:
        writer_started.set()
        writer.patch_habit(
            owner_id="owner-a",
            habit_id=habit.id,
            patch=HabitPatch(
                cadence=Cadence.daily(target=30, target_unit="minutes"),
                cadence_effective_on=date(2026, 12, 10),
            ),
            today=date(2026, 12, 9),
        )

    export_thread = Thread(target=export)
    export_thread.start()
    assert habit_read.wait(timeout=5)
    writer_thread = Thread(target=revise)
    writer_thread.start()
    assert writer_started.wait(timeout=5)
    continue_export.set()
    export_thread.join(timeout=5)
    writer_thread.join(timeout=5)

    assert len(exports) == 1
    exported = exports[0]
    assert exported.habits[0].habit.version == 0
    assert len(exported.habits[0].cadence_history) == 1
    assert writer.get_habit(owner_id="owner-a", habit_id=habit.id).version == 1
    reader_repository.close()
    writer_repository.close()


def test_habit_create_idempotency_survives_restart_and_concurrent_retries(
    tmp_path: Path,
) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    first_repository = SqliteHabitRepository(database)
    second_repository = SqliteHabitRepository(database)
    first = HabitService(first_repository)
    second = HabitService(second_repository)
    barrier = Barrier(2)
    results: list[str] = []
    errors: list[BaseException] = []

    def create(service: HabitService) -> None:
        try:
            barrier.wait()
            results.append(
                service.create_habit(
                    owner_id="owner-a",
                    name="Walk",
                    start_date=date(2026, 12, 9),
                    cadence=Cadence.daily(target=10, target_unit="minutes"),
                    idempotency_key="concurrent-habit-create",
                ).id
            )
        except BaseException as error:  # pragma: no cover - assertion reports it
            errors.append(error)

    threads = [Thread(target=create, args=(service,)) for service in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(set(results)) == 1
    assert len(first.list_habits(owner_id="owner-a")) == 1
    first_repository.close()
    second_repository.close()

    with SqliteHabitRepository(database) as restarted_repository:
        restarted = HabitService(restarted_repository)
        replayed = restarted.create_habit(
            owner_id="owner-a",
            name="Walk",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
            idempotency_key="concurrent-habit-create",
        )
        assert replayed.id == results[0]
        assert len(restarted.list_habits(owner_id="owner-a")) == 1


def test_event_ledger_survives_repository_restart(tmp_path: Path) -> None:
    """Persist effective and creation instants without rewriting either one."""
    database = tmp_path / "habit-goblin.sqlite3"
    occurred_at = datetime.fromisoformat("2026-12-09T08:00:00-08:00")
    created_at = datetime(2026, 12, 10, 18, tzinfo=UTC)
    with SqliteHabitRepository(database) as repository:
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
            kind=EventKind.COMPLETION,
            occurred_at=occurred_at,
            created_at=created_at,
            quantity=10,
            unit="minutes",
            note="Felt grounded",
            idempotency_key="persist-create",
        )

    with SqliteHabitRepository(database) as restarted_repository:
        restarted = HabitService(restarted_repository)
        events = restarted.list_events(owner_id="owner-a", habit_id=habit.id)

    assert events == [created]
    assert events[0].occurred_at == datetime(2026, 12, 9, 16, tzinfo=UTC)
    assert events[0].created_at == created_at


def test_owner_erasure_removes_every_owned_record_and_receipt(tmp_path: Path) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    private_event_note = "private-event-note-for-erasure-8a13"
    private_reflection = "private-reflection-for-erasure-4d27"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        erased = service.create_habit(
            owner_id="owner-a",
            name="Walk",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
            idempotency_key="create-habit",
        )
        preserved = service.create_habit(
            owner_id="owner-b",
            name="Read",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="pages"),
        )
        service.transition_habit(
            owner_id="owner-a",
            habit_id=erased.id,
            transition=Transition.PAUSE,
            now=datetime(2026, 12, 9, 18, tzinfo=UTC),
        )
        service.create_event(
            owner_id="owner-a",
            habit_id=erased.id,
            kind=EventKind.COMPLETION,
            occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            created_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            note=private_event_note,
            idempotency_key="create-event",
        )
        service.create_reminder(
            owner_id="owner-a",
            habit_id=erased.id,
            local_time=datetime(2026, 12, 9, 8).time(),
            timezone="UTC",
            idempotency_key="create-reminder",
        )
        service.review_experiment(
            owner_id="owner-a",
            habit_id=erased.id,
            energy_answer="steady",
            friction_answer="low",
            decision=ReviewDecision.KEEP,
            reviewed_at=datetime(2026, 12, 9, 20, tzinfo=UTC),
            today=date(2026, 12, 9),
            idempotency_key="create-review",
            reflection=private_reflection,
        )

        receipt = service.erase_owner_data(owner_id="owner-a")

        assert receipt.rows_erased == 10
        assert not service.list_habits(owner_id="owner-a")
        assert service.list_habits(owner_id="owner-b") == [preserved]

    owner_count_queries = (
        "SELECT COUNT(*) FROM habits WHERE owner_id = ?",
        "SELECT COUNT(*) FROM habit_create_idempotency_receipts WHERE owner_id = ?",
        "SELECT COUNT(*) FROM habit_events WHERE owner_id = ?",
        "SELECT COUNT(*) FROM event_idempotency_receipts WHERE owner_id = ?",
        "SELECT COUNT(*) FROM experiment_reviews WHERE owner_id = ?",
        "SELECT COUNT(*) FROM review_idempotency_receipts WHERE owner_id = ?",
        "SELECT COUNT(*) FROM reminders WHERE owner_id = ?",
        "SELECT COUNT(*) FROM reminder_idempotency_receipts WHERE owner_id = ?",
    )
    habit_count_queries = (
        "SELECT COUNT(*) FROM cadence_revisions WHERE habit_id = ?",
        "SELECT COUNT(*) FROM lifecycle_events WHERE habit_id = ?",
        "SELECT COUNT(*) FROM habit_events WHERE habit_id = ?",
        "SELECT COUNT(*) FROM experiment_reviews WHERE habit_id = ?",
        "SELECT COUNT(*) FROM reminders WHERE habit_id = ?",
    )
    with sqlite3.connect(database) as connection:
        for query in owner_count_queries:
            count = connection.execute(query, ("owner-a",)).fetchone()
            assert count == (0,)
        for query in habit_count_queries:
            count = connection.execute(query, (erased.id,)).fetchone()
            assert count == (0,)
    assert private_event_note.encode() not in database.read_bytes()
    assert private_reflection.encode() not in database.read_bytes()


def test_event_correction_and_deletion_are_durable_and_erase_notes(
    tmp_path: Path,
) -> None:
    """Persist corrections and remove sensitive note bytes on clear/delete."""
    database = tmp_path / "habit-goblin.sqlite3"
    first_note = "sensitive-note-to-clear-7f3c"
    second_note = "sensitive-note-to-delete-2a9d"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit = service.create_habit(
            owner_id="owner-a",
            name="Walk",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
        )
        corrected = service.create_event(
            owner_id="owner-a",
            habit_id=habit.id,
            kind=EventKind.PARTIAL,
            occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
            note=first_note,
            idempotency_key="create-note-clear",
        )
        deleted = service.create_event(
            owner_id="owner-a",
            habit_id=habit.id,
            kind=EventKind.SKIP,
            occurred_at=datetime(2026, 12, 10, 18, tzinfo=UTC),
            created_at=datetime(2026, 12, 10, 21, tzinfo=UTC),
            note=second_note,
            idempotency_key="create-note-delete",
        )
        corrected = service.update_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=corrected.id,
            expected_version=0,
            patch=EventPatch(note=None),
            idempotency_key="clear-note",
        )
        with pytest.raises(ConflictError, match="event_concurrent_update"):
            service.update_event(
                owner_id="owner-a",
                habit_id=habit.id,
                event_id=corrected.id,
                expected_version=0,
                patch=EventPatch(note="Stale note"),
                idempotency_key="stale-note-update",
            )
        with pytest.raises(ConflictError, match="event_concurrent_update"):
            service.delete_event(
                owner_id="owner-a",
                habit_id=habit.id,
                event_id=corrected.id,
                expected_version=0,
                idempotency_key="stale-note-delete",
            )
        service.delete_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=deleted.id,
            expected_version=0,
            idempotency_key="delete-note",
        )

    with SqliteHabitRepository(database) as restarted_repository:
        restarted = HabitService(restarted_repository)
        assert restarted.list_events(owner_id="owner-a", habit_id=habit.id) == [
            corrected
        ]

    database_bytes = database.read_bytes()
    assert first_note.encode() not in database_bytes
    assert second_note.encode() not in database_bytes


def test_event_idempotency_survives_restart_and_serializes_concurrent_retries(
    tmp_path: Path,
) -> None:
    """Create exactly one event across simultaneous durable retries."""
    database = tmp_path / "habit-goblin.sqlite3"
    first_repository = SqliteHabitRepository(database)
    first = HabitService(first_repository)
    habit = first.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    second_repository = SqliteHabitRepository(database)
    second = HabitService(second_repository)
    barrier = Barrier(2)
    results = []
    errors: list[BaseException] = []

    def create(service: HabitService) -> None:
        try:
            barrier.wait()
            results.append(
                service.create_event(
                    owner_id="owner-a",
                    habit_id=habit.id,
                    kind=EventKind.COMPLETION,
                    occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
                    created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
                    quantity=10,
                    unit="minutes",
                    note="Sensitive concurrent note",
                    idempotency_key="concurrent-create",
                )
            )
        except BaseException as error:
            errors.append(error)

    threads = [Thread(target=create, args=(service,)) for service in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(results) == 2
    assert len({result.id for result in results}) == 1
    assert sorted(result.replayed for result in results) == [False, True]
    assert len(first.list_events(owner_id="owner-a", habit_id=habit.id)) == 1
    first_repository.close()
    second_repository.close()

    with SqliteHabitRepository(database) as restarted_repository:
        restarted = HabitService(restarted_repository)
        replayed = restarted.create_event(
            owner_id="owner-a",
            habit_id=habit.id,
            kind=EventKind.COMPLETION,
            occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
            quantity=10,
            unit="minutes",
            note="Sensitive concurrent note",
            idempotency_key="concurrent-create",
        )

        corrected = restarted.update_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=replayed.id,
            expected_version=0,
            patch=EventPatch(note=None),
            idempotency_key="restart-correction",
        )
        correction_replay = restarted.update_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=replayed.id,
            expected_version=0,
            patch=EventPatch(note=None),
            idempotency_key="restart-correction",
        )
        deleted = restarted.delete_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=replayed.id,
            expected_version=1,
            idempotency_key="restart-delete",
        )
        deletion_replay = restarted.delete_event(
            owner_id="owner-a",
            habit_id=habit.id,
            event_id=replayed.id,
            expected_version=1,
            idempotency_key="restart-delete",
        )
        with pytest.raises(ConflictError, match="event_idempotency_conflict"):
            restarted.create_event(
                owner_id="owner-a",
                habit_id=habit.id,
                kind=EventKind.COMPLETION,
                occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
                created_at=datetime(2026, 12, 10, 20, tzinfo=UTC),
                note="Changed payload",
                idempotency_key="concurrent-create",
            )

    assert replayed.id == results[0].id
    assert replayed.replayed
    assert corrected.version == 1
    assert correction_replay.version == 1
    assert correction_replay.replayed
    assert not deleted.replayed
    assert deletion_replay.replayed


def test_schema_initialization_is_idempotent(tmp_path: Path) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    first = SqliteHabitRepository(database)
    first.close()
    second = SqliteHabitRepository(database)

    assert second.get_habit("missing") is None
    second.close()


def test_scalar_fields_and_archive_state_survive_restart(tmp_path: Path) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit = service.create_habit(
            owner_id="owner-a",
            name="Read",
            intention="Make room for wonder",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="pages"),
        )
        habit.integration_metadata["adepthood_stage"] = "Orange"
        repository.save_habit(habit)
        service.patch_habit(
            owner_id=habit.owner_id,
            habit_id=habit.id,
            patch=HabitPatch(
                end_date=date(2027, 1, 9),
                review_date=date(2026, 12, 23),
                smallest_completion_unit=0.5,
            ),
            today=date(2026, 12, 9),
        )
        archived_at = datetime(2026, 12, 10, 18, tzinfo=UTC)
        service.transition_habit(
            owner_id=habit.owner_id,
            habit_id=habit.id,
            transition=Transition.ARCHIVE,
            now=archived_at,
        )

    with SqliteHabitRepository(database) as restarted_repository:
        restarted = HabitService(restarted_repository)
        loaded = restarted.get_habit(owner_id=habit.owner_id, habit_id=habit.id)

        assert loaded.intention == "Make room for wonder"
        assert loaded.end_date == date(2027, 1, 9)
        assert loaded.review_date == date(2026, 12, 23)
        assert loaded.smallest_completion_unit == 0.5
        assert loaded.archived_at == archived_at
        assert loaded.paused_at is None
        assert loaded.integration_metadata == {"adepthood_stage": "Orange"}


def test_transition_rolls_back_when_history_insert_fails(tmp_path: Path) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit = service.create_habit(
            owner_id="owner-a",
            name="Walk",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
        )
        trigger_sql = """
            CREATE TRIGGER reject_lifecycle_event
            BEFORE INSERT ON lifecycle_events
            BEGIN
                SELECT RAISE(ABORT, 'injected lifecycle failure');
            END
        """
        with sqlite3.connect(database) as connection:
            connection.execute(trigger_sql)

        with pytest.raises(sqlite3.IntegrityError):
            service.transition_habit(
                owner_id=habit.owner_id,
                habit_id=habit.id,
                transition=Transition.PAUSE,
                now=datetime(2026, 12, 9, 18, tzinfo=UTC),
            )

        loaded = service.get_habit(owner_id=habit.owner_id, habit_id=habit.id)
        assert loaded.state is HabitState.ACTIVE
        assert loaded.paused_at is None


def test_same_timestamp_transitions_have_independent_event_identity(
    tmp_path: Path,
) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit = service.create_habit(
            owner_id="owner-a",
            name="Meditate",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
        )
        occurred_at = datetime(2026, 12, 9, 18, tzinfo=UTC)

        for transition in (Transition.PAUSE, Transition.RESUME, Transition.PAUSE):
            result = service.transition_habit(
                owner_id=habit.owner_id,
                habit_id=habit.id,
                transition=transition,
                now=occurred_at,
            )
            assert result.changed

        history = service.lifecycle_history(owner_id=habit.owner_id, habit_id=habit.id)

        assert [event.transition for event in history] == [
            Transition.PAUSE,
            Transition.RESUME,
            Transition.PAUSE,
        ]
        assert len({event.id for event in history}) == 3


def test_stale_write_cannot_overwrite_concurrent_transition(tmp_path: Path) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    with (
        SqliteHabitRepository(database) as first_repository,
        SqliteHabitRepository(database) as second_repository,
    ):
        first = HabitService(first_repository)
        second = HabitService(second_repository)
        habit = first.create_habit(
            owner_id="owner-a",
            name="Walk",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
        )
        stale = first.get_habit(owner_id=habit.owner_id, habit_id=habit.id)
        archived_at = datetime(2026, 12, 10, 18, tzinfo=UTC)
        second.transition_habit(
            owner_id=habit.owner_id,
            habit_id=habit.id,
            transition=Transition.ARCHIVE,
            now=archived_at,
        )
        stale.name = "Stale rename"

        with pytest.raises(ConflictError, match="habit_concurrent_update"):
            first_repository.save_habit(stale)

        current = first.get_habit(owner_id=habit.owner_id, habit_id=habit.id)
        assert current.name == "Walk"
        assert current.state is HabitState.ARCHIVED
        assert current.archived_at == archived_at


def test_shared_connection_serializes_complete_transactions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevent one request from rolling back another request's transaction."""
    database = tmp_path / "habit-goblin.sqlite3"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit = service.create_habit(
            owner_id="owner-a",
            name="Walk",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
        )
        stale = service.get_habit(owner_id=habit.owner_id, habit_id=habit.id)
        stale.name = "Stale rename"
        transition_updated = Event()
        release_transition = Event()
        stale_started = Event()
        stale_done = Event()
        errors: list[BaseException] = []
        original_insert = repository._insert_lifecycle_event

        def blocking_insert(event: LifecycleEvent) -> None:
            transition_updated.set()
            assert release_transition.wait(timeout=2)
            original_insert(event)

        monkeypatch.setattr(repository, "_insert_lifecycle_event", blocking_insert)

        def pause() -> None:
            service.transition_habit(
                owner_id=habit.owner_id,
                habit_id=habit.id,
                transition=Transition.PAUSE,
                now=datetime(2026, 12, 9, 18, tzinfo=UTC),
            )

        def save_stale() -> None:
            stale_started.set()
            try:
                repository.save_habit(stale)
            except ConflictError as error:
                errors.append(error)
            finally:
                stale_done.set()

        pause_thread = Thread(target=pause)
        stale_thread = Thread(target=save_stale)
        pause_thread.start()
        assert transition_updated.wait(timeout=2)
        stale_thread.start()
        assert stale_started.wait(timeout=2)
        assert not stale_done.wait(timeout=0.1)

        release_transition.set()
        pause_thread.join(timeout=2)
        stale_thread.join(timeout=2)

        assert not pause_thread.is_alive()
        assert not stale_thread.is_alive()
        assert len(errors) == 1
        current = service.get_habit(owner_id=habit.owner_id, habit_id=habit.id)
        history = service.lifecycle_history(
            owner_id=habit.owner_id,
            habit_id=habit.id,
        )
        assert current.state is HabitState.PAUSED
        assert current.name == "Walk"
        assert [event.transition for event in history] == [Transition.PAUSE]


def test_sqlite_lifecycle_history_orders_offsets_by_instant(tmp_path: Path) -> None:
    database = tmp_path / "habit-goblin.sqlite3"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit = service.create_habit(
            owner_id="owner-a",
            name="Meditate",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=10, target_unit="minutes"),
        )
        first = datetime.fromisoformat("2026-12-09T12:00:00+02:00")
        second = datetime.fromisoformat("2026-12-09T10:30:00+00:00")
        service.transition_habit(
            owner_id=habit.owner_id,
            habit_id=habit.id,
            transition=Transition.PAUSE,
            now=first,
        )
        service.transition_habit(
            owner_id=habit.owner_id,
            habit_id=habit.id,
            transition=Transition.RESUME,
            now=second,
        )

        history = service.lifecycle_history(owner_id=habit.owner_id, habit_id=habit.id)

        assert [event.occurred_at for event in history] == [first, second]
