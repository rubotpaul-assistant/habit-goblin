"""Owner-scoped reminder record acceptance tests."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time
from pathlib import Path
from threading import Barrier, Thread
from unittest.mock import patch

import pytest

from habit_goblin.domain import (
    Cadence,
    Reminder,
    ReminderDeletionReceipt,
    ReminderIdempotencyRequest,
    ReminderOperation,
    ReminderPatch,
    Transition,
)
from habit_goblin.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from habit_goblin.repository import InMemoryHabitRepository, SqliteHabitRepository
from habit_goblin.service import HabitService


class _ReminderDeleteRaceRepository(InMemoryHabitRepository):
    """Commit an identical delete between replay and ownership checks."""

    def __init__(self) -> None:
        super().__init__()
        self._race_reminder_id: str | None = None
        self._race_expected_version = 0
        self._race_request: ReminderIdempotencyRequest | None = None

    def arm_delete_race(self, reminder_id: str, *, expected_version: int) -> None:
        self._race_reminder_id = reminder_id
        self._race_expected_version = expected_version

    def replay_reminder_mutation(
        self, request: ReminderIdempotencyRequest
    ) -> Reminder | ReminderDeletionReceipt | None:
        if (
            self._race_reminder_id is not None
            and request.operation is ReminderOperation.DELETE
            and self._race_request is None
        ):
            self._race_request = request
        return super().replay_reminder_mutation(request)

    def get_reminder(self, reminder_id: str) -> Reminder | None:
        if reminder_id == self._race_reminder_id and self._race_request is not None:
            race_request = self._race_request
            self._race_reminder_id = None
            self._race_request = None
            super().delete_reminder(
                reminder_id,
                expected_version=self._race_expected_version,
                idempotency=race_request,
            )
            return None
        return super().get_reminder(reminder_id)


class _ReminderUpdateRaceRepository(InMemoryHabitRepository):
    """Commit an identical update between replay and version checks."""

    def __init__(self) -> None:
        super().__init__()
        self._race_reminder: Reminder | None = None
        self._race_request: ReminderIdempotencyRequest | None = None

    def arm_update_race(self, reminder: Reminder) -> None:
        self._race_reminder = reminder

    def replay_reminder_mutation(
        self, request: ReminderIdempotencyRequest
    ) -> Reminder | ReminderDeletionReceipt | None:
        if (
            self._race_reminder is not None
            and request.operation is ReminderOperation.UPDATE
            and self._race_request is None
        ):
            self._race_request = request
        return super().replay_reminder_mutation(request)

    def get_reminder(self, reminder_id: str) -> Reminder | None:
        if self._race_reminder is not None and self._race_reminder.id == reminder_id:
            race_reminder = self._race_reminder
            race_request = self._race_request
            self._race_reminder = None
            self._race_request = None
            if race_request is not None:
                super().save_reminder(
                    race_reminder,
                    expected_version=race_reminder.version,
                    idempotency=race_request,
                )
        return super().get_reminder(reminder_id)


@pytest.fixture
def service() -> HabitService:
    """Create an isolated reminder service."""
    return HabitService(InMemoryHabitRepository())


def _habit(service: HabitService, *, owner_id: str = "owner-a") -> str:
    return service.create_habit(
        owner_id=owner_id,
        name="Walk",
        start_date=date(2026, 12, 1),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    ).id


def _scheduled_service(now: list[datetime]) -> HabitService:
    return HabitService(InMemoryHabitRepository(), clock=lambda: now[0])


def test_due_reminders_respect_owner_schedule_and_local_midnight() -> None:
    """Derive each occurrence from its explicit zone and the trusted UTC clock."""
    now = [datetime(2026, 12, 11, 7, 59, 45, tzinfo=UTC)]
    service = _scheduled_service(now)
    habit_id = _habit(service)
    service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(0),
        timezone="America/Los_Angeles",
        idempotency_key="midnight",
    )

    assert not service.reminders_due(owner_id="owner-a").dispatches
    now[0] = datetime(2026, 12, 11, 8, 0, 30, tzinfo=UTC)
    result = service.reminders_due(owner_id="owner-a")

    assert len(result.dispatches) == 1
    assert result.evaluated_at == now[0]
    assert result.dispatches[0].scheduled_for == datetime(2026, 12, 11, 8, tzinfo=UTC)
    assert not service.reminders_due(owner_id="owner-b").dispatches


def test_due_reminders_follow_lifecycle_without_rewriting_schedule() -> None:
    """Pause suppresses dispatch and resume restores the retained reminder."""
    now = [datetime(2026, 12, 11, 15, 30, tzinfo=UTC)]
    service = _scheduled_service(now)
    habit_id = _habit(service)
    reminder = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(7, 30),
        timezone="America/Los_Angeles",
        idempotency_key="morning",
    )

    assert service.reminders_due(owner_id="owner-a").dispatches
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit_id,
        transition=Transition.PAUSE,
        now=now[0],
    )
    assert not service.reminders_due(owner_id="owner-a").dispatches
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit_id,
        transition=Transition.RESUME,
        now=now[0],
    )

    dispatches = service.reminders_due(owner_id="owner-a").dispatches
    assert [item.reminder for item in dispatches] == [reminder]


def test_due_reminders_have_deterministic_dst_gap_and_fold_policy() -> None:
    """Skip nonexistent wall times and dispatch the first repeated wall time once."""
    now = [datetime(2026, 3, 8, 10, 30, tzinfo=UTC)]
    service = _scheduled_service(now)
    habit_id = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=date(2026, 1, 1),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    ).id
    service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(2, 30),
        timezone="America/Los_Angeles",
        idempotency_key="spring-gap",
    )

    assert not service.reminders_due(owner_id="owner-a").dispatches

    now[0] = datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
    service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(1, 30),
        timezone="America/Los_Angeles",
        idempotency_key="fall-fold",
    )
    first = service.reminders_due(owner_id="owner-a").dispatches
    now[0] = datetime(2026, 11, 1, 9, 30, tzinfo=UTC)
    second = service.reminders_due(owner_id="owner-a").dispatches

    assert len(first) == 1
    assert first[0].scheduled_for == datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
    assert not second


def test_reminder_crud_is_owner_scoped_and_idempotent(service: HabitService) -> None:
    """Create, revise, list, and delete one reminder without cross-owner access."""
    habit_id = _habit(service)
    created = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(7, 30),
        timezone="America/Los_Angeles",
        idempotency_key="create-morning",
    )
    replayed = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(7, 30),
        timezone="America/Los_Angeles",
        idempotency_key="create-morning",
    )

    assert replayed.id == created.id
    assert replayed.replayed
    assert service.list_reminders(owner_id="owner-a", habit_id=habit_id) == [created]
    with pytest.raises(ForbiddenError, match="habit_forbidden"):
        service.list_reminders(owner_id="owner-b", habit_id=habit_id)

    updated = service.update_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        reminder_id=created.id,
        expected_version=0,
        patch=ReminderPatch(local_time=time(8), timezone="America/New_York"),
        idempotency_key="move-morning",
    )

    assert updated.local_time == time(8)
    assert updated.timezone == "America/New_York"
    assert updated.version == 1
    deleted = service.delete_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        reminder_id=created.id,
        expected_version=1,
        idempotency_key="delete-morning",
    )
    replayed_delete = service.delete_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        reminder_id=created.id,
        expected_version=1,
        idempotency_key="delete-morning",
    )

    assert deleted.deleted
    assert replayed_delete.replayed
    assert not service.list_reminders(owner_id="owner-a", habit_id=habit_id)


def test_reminder_validation_and_conflicts_have_stable_errors(
    service: HabitService,
) -> None:
    """Reject host-dependent zones, zoned wall clocks, and changed retries."""
    habit_id = _habit(service)
    with pytest.raises(ValidationError, match="timezone_invalid"):
        service.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time(7),
            timezone="localtime",
            idempotency_key="bad-zone",
        )
    with pytest.raises(ValidationError, match="reminder_local_time_invalid"):
        service.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time.fromisoformat("07:00+00:00"),
            timezone="UTC",
            idempotency_key="bad-time",
        )

    created = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(7),
        timezone="UTC",
        idempotency_key="same-key",
    )
    with pytest.raises(ConflictError, match="reminder_idempotency_conflict"):
        service.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time(8),
            timezone="UTC",
            idempotency_key="same-key",
        )
    with pytest.raises(ConflictError, match="reminder_concurrent_update"):
        service.update_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=4,
            patch=ReminderPatch(local_time=time(9)),
            idempotency_key="stale-update",
        )
    with pytest.raises(NotFoundError, match="reminder_not_found"):
        service.update_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id="missing",
            expected_version=0,
            patch=ReminderPatch(local_time=time(9)),
            idempotency_key="missing-update",
        )


def test_raced_identical_reminder_update_replays_durable_winner() -> None:
    """Return the committed update when it lands after the first receipt lookup."""
    repository = _ReminderUpdateRaceRepository()
    service = HabitService(repository)
    habit_id = _habit(service)
    created = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(7),
        timezone="UTC",
        idempotency_key="create-raced-update",
    )
    repository.arm_update_race(replace(created, local_time=time(8)))

    replayed = service.update_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        reminder_id=created.id,
        expected_version=0,
        patch=ReminderPatch(local_time=time(8)),
        idempotency_key="raced-update",
    )

    assert replayed.local_time == time(8)
    assert replayed.version == 1
    assert replayed.replayed


def test_raced_identical_reminder_delete_replays_durable_winner() -> None:
    """Return the committed receipt when deletion wins before ownership lookup."""
    repository = _ReminderDeleteRaceRepository()
    service = HabitService(repository)
    habit_id = _habit(service)
    created = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(7),
        timezone="UTC",
        idempotency_key="create-raced-delete",
    )
    repository.arm_delete_race(created.id, expected_version=0)

    replayed = service.delete_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        reminder_id=created.id,
        expected_version=0,
        idempotency_key="raced-delete",
    )

    assert replayed.deleted
    assert replayed.replayed


def test_reminders_and_idempotency_survive_sqlite_restart(tmp_path: Path) -> None:
    """Persist one authoritative reminder and its retry receipt."""
    database = tmp_path / "habit-goblin.sqlite3"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit_id = _habit(service)
        created = service.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time(7, 15),
            timezone="America/Los_Angeles",
            idempotency_key="persist-reminder",
        )

    with SqliteHabitRepository(database) as repository:
        restarted = HabitService(repository)
        reminders = restarted.list_reminders(
            owner_id="owner-a",
            habit_id=habit_id,
        )
        replayed = restarted.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time(7, 15),
            timezone="America/Los_Angeles",
            idempotency_key="persist-reminder",
        )

    assert reminders == [created]
    assert replayed.id == created.id
    assert replayed.replayed


def test_concurrent_sqlite_reminder_retries_create_one_authoritative_record(
    tmp_path: Path,
) -> None:
    """Serialize raced retries into one reminder and one durable receipt."""
    database = tmp_path / "concurrent-reminders.sqlite3"
    with (
        SqliteHabitRepository(database) as first_repository,
        SqliteHabitRepository(database) as second_repository,
    ):
        first = HabitService(first_repository)
        second = HabitService(second_repository)
        habit_id = _habit(first)
        barrier = Barrier(2)

        def synchronize(
            replay: Callable[
                [ReminderIdempotencyRequest],
                Reminder | ReminderDeletionReceipt | None,
            ],
        ) -> Callable[
            [ReminderIdempotencyRequest],
            Reminder | ReminderDeletionReceipt | None,
        ]:
            def synchronized_replay(
                request: ReminderIdempotencyRequest,
            ) -> Reminder | ReminderDeletionReceipt | None:
                replayed = replay(request)
                if replayed is None:
                    barrier.wait()
                return replayed

            return synchronized_replay

        reminders: list[Reminder] = []
        errors: list[Exception] = []

        def create(service: HabitService) -> None:
            try:
                reminders.append(
                    service.create_reminder(
                        owner_id="owner-a",
                        habit_id=habit_id,
                        local_time=time(7, 15),
                        timezone="America/Los_Angeles",
                        idempotency_key="concurrent-reminder",
                    )
                )
            except Exception as error:  # pragma: no cover - asserted below
                errors.append(error)

        with (
            patch.object(
                first_repository,
                "replay_reminder_mutation",
                synchronize(first_repository.replay_reminder_mutation),
            ),
            patch.object(
                second_repository,
                "replay_reminder_mutation",
                synchronize(second_repository.replay_reminder_mutation),
            ),
        ):
            threads = [
                Thread(target=create, args=(service,)) for service in (first, second)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert not errors
        assert len(reminders) == 2
        assert len({reminder.id for reminder in reminders}) == 1
        assert sorted(reminder.replayed for reminder in reminders) == [False, True]
        assert len(first.list_reminders(owner_id="owner-a", habit_id=habit_id)) == 1


def test_sqlite_reminder_edits_and_deletion_receipts_survive_restart(
    tmp_path: Path,
) -> None:
    """Persist reminder corrections and a durable deletion receipt."""
    database = tmp_path / "habit-goblin.sqlite3"
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit_id = _habit(service)
        created = service.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time(7),
            timezone="UTC",
            idempotency_key="create-editable",
        )
        updated = service.update_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=0,
            patch=ReminderPatch(local_time=time(8, 30)),
            idempotency_key="edit-durable",
        )
        replayed_update = service.update_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=0,
            patch=ReminderPatch(local_time=time(8, 30)),
            idempotency_key="edit-durable",
        )
        deleted = service.delete_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=1,
            idempotency_key="delete-durable",
        )

    with SqliteHabitRepository(database) as repository:
        restarted = HabitService(repository)
        replayed_delete = restarted.delete_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=1,
            idempotency_key="delete-durable",
        )
        assert not restarted.list_reminders(
            owner_id="owner-a",
            habit_id=habit_id,
        )

    assert updated.local_time == time(8, 30)
    assert replayed_update == updated
    assert replayed_update.replayed
    assert deleted.deleted
    assert replayed_delete.replayed


def test_reminder_mutations_reject_invalid_retry_and_record_boundaries(
    service: HabitService,
) -> None:
    """Keep keys, patches, and reminder identifiers inside stable boundaries."""
    habit_id = _habit(service)
    other_habit_id = _habit(service)
    with pytest.raises(ValidationError, match="reminder_idempotency_key_invalid"):
        service.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time(7),
            timezone="UTC",
            idempotency_key=" ",
        )
    created = service.create_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        local_time=time(7),
        timezone="UTC",
        idempotency_key="create-boundary",
    )
    with pytest.raises(NotFoundError, match="reminder_not_found"):
        service.update_reminder(
            owner_id="owner-a",
            habit_id=other_habit_id,
            reminder_id=created.id,
            expected_version=0,
            patch=ReminderPatch(timezone="America/Los_Angeles"),
            idempotency_key="wrong-habit",
        )
    with pytest.raises(ValidationError, match="timezone_invalid"):
        service.update_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=0,
            patch=ReminderPatch(timezone="right/UTC"),
            idempotency_key="bad-zone-patch",
        )
    with pytest.raises(ValidationError, match="reminder_local_time_invalid"):
        service.update_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=0,
            patch=ReminderPatch(local_time=time.fromisoformat("07:00+00:00")),
            idempotency_key="bad-time-patch",
        )
    with pytest.raises(NotFoundError, match="reminder_not_found"):
        service.delete_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id="missing",
            expected_version=0,
            idempotency_key="missing-delete",
        )

    updated = service.update_reminder(
        owner_id="owner-a",
        habit_id=habit_id,
        reminder_id=created.id,
        expected_version=0,
        patch=ReminderPatch(timezone="America/Los_Angeles"),
        idempotency_key="update-boundary",
    )
    assert updated.timezone == "America/Los_Angeles"
    with pytest.raises(ConflictError, match="reminder_idempotency_conflict"):
        service.update_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            reminder_id=created.id,
            expected_version=0,
            patch=ReminderPatch(timezone="America/New_York"),
            idempotency_key="update-boundary",
        )


def test_repositories_reject_stale_and_missing_reminder_writes(
    tmp_path: Path,
) -> None:
    """Keep repository-level optimistic writes atomic across both backends."""
    repositories: tuple[
        InMemoryHabitRepository | SqliteHabitRepository,
        ...,
    ] = (
        InMemoryHabitRepository(),
        SqliteHabitRepository(tmp_path / "repository-boundaries.sqlite3"),
    )
    for index, repository in enumerate(repositories):
        service = HabitService(repository)
        habit_id = _habit(service)
        created = service.create_reminder(
            owner_id="owner-a",
            habit_id=habit_id,
            local_time=time(7),
            timezone="UTC",
            idempotency_key=f"create-direct-{index}",
        )
        stale_request = ReminderIdempotencyRequest(
            owner_id="owner-a",
            operation=ReminderOperation.UPDATE,
            key="stale-direct",
            request_hash="stale-hash",
        )
        with pytest.raises(ConflictError, match="reminder_concurrent_update"):
            repository.save_reminder(
                replace(created, local_time=time(8)),
                expected_version=4,
                idempotency=stale_request,
            )
        missing_request = ReminderIdempotencyRequest(
            owner_id="owner-a",
            operation=ReminderOperation.UPDATE,
            key="missing-direct",
            request_hash="missing-hash",
        )
        with pytest.raises(ConflictError, match="reminder_concurrent_update"):
            repository.save_reminder(
                Reminder(
                    id="missing",
                    owner_id="owner-a",
                    habit_id=habit_id,
                    local_time=time(8),
                    timezone="UTC",
                ),
                expected_version=0,
                idempotency=missing_request,
            )
        delete_request = ReminderIdempotencyRequest(
            owner_id="owner-a",
            operation=ReminderOperation.DELETE,
            key="missing-delete-direct",
            request_hash="missing-delete-hash",
        )
        with pytest.raises(ConflictError, match="reminder_concurrent_update"):
            repository.delete_reminder(
                "missing",
                expected_version=0,
                idempotency=delete_request,
            )
        if isinstance(repository, SqliteHabitRepository):
            repository.close()
