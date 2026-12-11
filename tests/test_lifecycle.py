"""Acceptance tests for the independent Habit Goblin domain service."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Event

import pytest

from habit_goblin.domain import (
    Cadence,
    EventKind,
    Habit,
    HabitPatch,
    HabitState,
    OwnerErasureReceipt,
    ReviewDecision,
    Transition,
)
from habit_goblin.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService


class _EraseAfterOwnedReadRepository(InMemoryHabitRepository):
    """Erase an owner after returning the stale parent read to a writer."""

    armed = False

    def get_habit(self, habit_id: str) -> Habit | None:
        habit = super().get_habit(habit_id)
        if self.armed and habit is not None:
            self.armed = False
            self.erase_owner_data(habit.owner_id)
        return habit


class _PauseDuringParentWriteRepository(InMemoryHabitRepository):
    """Pause after a version check so erasure can contend for the write lock."""

    def __init__(self) -> None:
        super().__init__()
        self.version_checked = Event()
        self.allow_write = Event()
        self.erasure_started = Event()
        self.erasure_finished = Event()

    def _assert_current_version(self, habit: Habit) -> None:
        super()._assert_current_version(habit)
        self.version_checked.set()
        if not self.allow_write.wait(timeout=1):
            raise AssertionError

    def erase_owner_data(self, owner_id: str) -> OwnerErasureReceipt:
        self.erasure_started.set()
        receipt = super().erase_owner_data(owner_id)
        self.erasure_finished.set()
        return receipt


@pytest.fixture
def service() -> HabitService:
    """Create a service with isolated service-owned storage."""
    return HabitService(InMemoryHabitRepository())


def test_create_assigns_service_id_and_owner(service: HabitService) -> None:
    habit = service.create_habit(
        owner_id="adepthood:user:42",
        name="Morning walk",
        intention="Meet the morning gently",
        start_date=date(2026, 12, 9),
        smallest_completion_unit=1,
        cadence=Cadence.daily(target=15, target_unit="minutes"),
    )

    assert habit.id
    assert habit.owner_id == "adepthood:user:42"
    assert habit.state is HabitState.ACTIVE


def test_create_is_owner_scoped_idempotent_and_listable(service: HabitService) -> None:
    first = service.create_habit(
        owner_id="owner-a",
        name="  Morning walk  ",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
        idempotency_key="offline-create-1",
    )
    replayed = service.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
        idempotency_key="offline-create-1",
    )
    other_owner = service.create_habit(
        owner_id="owner-b",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
        idempotency_key="offline-create-1",
    )

    assert replayed == first
    assert service.list_habits(owner_id="owner-a") == [first]
    assert service.list_habits(owner_id="owner-b") == [other_owner]

    with pytest.raises(ConflictError, match="habit_idempotency_conflict"):
        service.create_habit(
            owner_id="owner-a",
            name="Changed payload",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=15, target_unit="minutes"),
            idempotency_key="offline-create-1",
        )


def test_owner_erasure_is_scoped_idempotent_and_releases_receipts(
    service: HabitService,
) -> None:
    erased = service.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
        idempotency_key="offline-create-1",
    )
    preserved = service.create_habit(
        owner_id="owner-b",
        name="Read",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="pages"),
        idempotency_key="offline-create-1",
    )

    receipt = service.erase_owner_data(owner_id="owner-a")

    assert receipt.rows_erased == 3
    assert not service.list_habits(owner_id="owner-a")
    assert service.list_habits(owner_id="owner-b") == [preserved]
    assert service.erase_owner_data(owner_id="owner-a").rows_erased == 0

    recreated = service.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
        idempotency_key="offline-create-1",
    )
    assert recreated.id != erased.id


@pytest.mark.parametrize("write_kind", ["event", "reminder", "keep_review"])
def test_owner_erasure_serializes_in_flight_child_writes(write_kind: str) -> None:
    repository = _EraseAfterOwnedReadRepository()
    raced_service = HabitService(repository)
    habit = raced_service.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
    )
    repository.armed = True

    with pytest.raises(ConflictError, match="habit_concurrent_update"):
        if write_kind == "event":
            raced_service.create_event(
                owner_id="owner-a",
                habit_id=habit.id,
                kind=EventKind.COMPLETION,
                occurred_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
                created_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
                note="must not survive erasure",
                idempotency_key="event-race",
            )
        elif write_kind == "reminder":
            raced_service.create_reminder(
                owner_id="owner-a",
                habit_id=habit.id,
                local_time=datetime(2026, 12, 9, 8).time(),
                timezone="UTC",
                idempotency_key="reminder-race",
            )
        else:
            raced_service.review_experiment(
                owner_id="owner-a",
                habit_id=habit.id,
                energy_answer="steady",
                friction_answer="low",
                decision=ReviewDecision.KEEP,
                reviewed_at=datetime(2026, 12, 9, 20, tzinfo=UTC),
                today=date(2026, 12, 9),
                idempotency_key="review-race",
                reflection="must not survive erasure",
            )

    assert repository.erase_owner_data("owner-a").rows_erased == 0


@pytest.mark.parametrize("write_kind", ["patch", "transition"])
def test_owner_erasure_serializes_in_flight_parent_writes(write_kind: str) -> None:
    repository = _PauseDuringParentWriteRepository()
    raced_service = HabitService(repository)
    habit = raced_service.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        intention="must not survive erasure",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=15, target_unit="minutes"),
    )

    def writer() -> object:
        if write_kind == "patch":
            return raced_service.patch_habit(
                owner_id="owner-a",
                habit_id=habit.id,
                patch=HabitPatch(name="Updated walk"),
                today=date(2026, 12, 9),
            )
        return raced_service.transition_habit(
            owner_id="owner-a",
            habit_id=habit.id,
            transition=Transition.PAUSE,
            now=datetime(2026, 12, 9, 18, tzinfo=UTC),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(writer)
        assert repository.version_checked.wait(timeout=1)
        erasure = pool.submit(repository.erase_owner_data, "owner-a")
        assert repository.erasure_started.wait(timeout=1)
        assert not repository.erasure_finished.wait(timeout=0.05)
        repository.allow_write.set()

        write.result(timeout=1)
        assert erasure.result(timeout=1).rows_erased >= 2

    assert not raced_service.list_habits(owner_id="owner-a")
    assert repository.erase_owner_data("owner-a").rows_erased == 0


def test_create_rejects_invalid_idempotency_key(service: HabitService) -> None:
    with pytest.raises(ValidationError, match="habit_idempotency_key_invalid"):
        service.create_habit(
            owner_id="owner-a",
            name="Walk",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=15, target_unit="minutes"),
            idempotency_key=" ",
        )


def test_owner_isolation_does_not_expose_habit(service: HabitService) -> None:
    habit = service.create_habit(
        owner_id="owner-a",
        name="Read",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="pages"),
    )

    with pytest.raises(ForbiddenError):
        service.get_habit(owner_id="owner-b", habit_id=habit.id)


def test_future_cadence_revision_preserves_history(service: HabitService) -> None:
    today = date(2026, 12, 9)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=today,
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    revised = Cadence.weekly(
        target=3,
        target_unit="sessions",
        days_of_week=("Mon", "Wed", "Fri"),
    )

    service.patch_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        patch=HabitPatch(
            cadence=revised,
            cadence_effective_on=today + timedelta(days=7),
        ),
        today=today,
    )

    history = service.cadence_history(owner_id="owner-a", habit_id=habit.id)
    assert [revision.cadence for revision in history] == [habit.cadence, revised]
    assert history[0].effective_on == today
    assert history[1].effective_on == today + timedelta(days=7)


def test_cadence_revision_must_be_future_effective(service: HabitService) -> None:
    today = date(2026, 12, 9)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=today,
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )

    with pytest.raises(ValidationError):
        service.patch_habit(
            owner_id="owner-a",
            habit_id=habit.id,
            patch=HabitPatch(
                cadence=Cadence.daily(target=20, target_unit="minutes"),
                cadence_effective_on=today,
            ),
            today=today,
        )


def test_transitions_are_idempotent_and_history_preserving(
    service: HabitService,
) -> None:
    habit = service.create_habit(
        owner_id="owner-a",
        name="Meditate",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    pause_at = datetime(2026, 12, 9, 18, tzinfo=UTC)

    first = service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.PAUSE,
        now=pause_at,
    )
    repeated = service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.PAUSE,
        now=pause_at + timedelta(minutes=1),
    )

    assert first.changed
    assert not repeated.changed
    assert repeated.habit.state is HabitState.PAUSED
    assert len(service.lifecycle_history(owner_id="owner-a", habit_id=habit.id)) == 1


def test_lifecycle_history_orders_offset_timestamps_by_instant(
    service: HabitService,
) -> None:
    habit = service.create_habit(
        owner_id="owner-a",
        name="Meditate",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    first = datetime.fromisoformat("2026-12-09T12:00:00+02:00")
    second = datetime.fromisoformat("2026-12-09T10:30:00+00:00")
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.PAUSE,
        now=first,
    )
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.RESUME,
        now=second,
    )

    history = service.lifecycle_history(owner_id="owner-a", habit_id=habit.id)

    assert [event.occurred_at for event in history] == [first, second]


def test_archived_habit_cannot_resume(service: HabitService) -> None:
    habit = service.create_habit(
        owner_id="owner-a",
        name="Stretch",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=5, target_unit="minutes"),
    )
    now = datetime(2026, 12, 9, 18, tzinfo=UTC)
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.ARCHIVE,
        now=now,
    )

    with pytest.raises(ConflictError):
        service.transition_habit(
            owner_id="owner-a",
            habit_id=habit.id,
            transition=Transition.RESUME,
            now=now + timedelta(days=1),
        )


def test_lifecycle_transition_requires_offset_timestamp(service: HabitService) -> None:
    habit = service.create_habit(
        owner_id="owner-a",
        name="Stretch",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=5, target_unit="minutes"),
    )

    with pytest.raises(ValidationError, match="lifecycle_timestamp_invalid"):
        service.transition_habit(
            owner_id="owner-a",
            habit_id=habit.id,
            transition=Transition.PAUSE,
            now=datetime(2026, 12, 9, 18),
        )


def test_patch_updates_scalar_fields_atomically(service: HabitService) -> None:
    habit = service.create_habit(
        owner_id="owner-a",
        name="Read",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=10, target_unit="pages"),
    )

    updated = service.patch_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        patch=HabitPatch(
            name=" Read deeply ",
            intention="Make room for wonder",
            end_date=date(2027, 1, 9),
            review_date=date(2026, 12, 23),
            smallest_completion_unit=0.5,
        ),
        today=date(2026, 12, 9),
    )

    assert updated.name == "Read deeply"
    assert updated.intention == "Make room for wonder"
    assert updated.end_date == date(2027, 1, 9)
    assert updated.review_date == date(2026, 12, 23)
    assert updated.smallest_completion_unit == 0.5

    cleared = service.patch_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        patch=HabitPatch(intention=None, end_date=None, review_date=None),
        today=date(2026, 12, 9),
    )

    assert cleared.name == "Read deeply"
    assert cleared.intention is None
    assert cleared.end_date is None
    assert cleared.review_date is None


def test_invalid_cadence_target_is_rejected() -> None:
    with pytest.raises(ValidationError, match="cadence_target_invalid"):
        Cadence.daily(target=0, target_unit="minutes")


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_non_finite_smallest_completion_unit_is_rejected(
    service: HabitService,
    value: float,
) -> None:
    with pytest.raises(ValidationError, match="smallest_unit_invalid"):
        service.create_habit(
            owner_id="owner-a",
            name="Read",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=1, target_unit="page"),
            smallest_completion_unit=value,
        )


@pytest.mark.parametrize(
    "factory",
    [
        lambda: Cadence(
            target=1,
            target_unit="session",
            frequency_unit="yearly",
        ),
        lambda: Cadence.weekly(
            target=1,
            target_unit="session",
            days_of_week=(),
        ),
        lambda: Cadence.weekly(
            target=1,
            target_unit="session",
            days_of_week=("Mon", "Mon"),
        ),
        lambda: Cadence(
            target=1,
            target_unit="session",
            frequency_unit="per_day",
            days_of_week=("Mon",),
        ),
    ],
)
def test_invalid_cadence_shapes_are_rejected(factory: Callable[[], Cadence]) -> None:
    with pytest.raises(ValidationError):
        factory()


def test_invalid_create_and_patch_values_are_rejected(service: HabitService) -> None:
    with pytest.raises(ValidationError):
        service.create_habit(
            owner_id=" ",
            name="Read",
            start_date=date(2026, 12, 9),
            cadence=Cadence.daily(target=1, target_unit="page"),
        )
    habit = service.create_habit(
        owner_id="owner-a",
        name="Read",
        start_date=date(2026, 12, 9),
        cadence=Cadence.daily(target=1, target_unit="page"),
    )
    for patch in (
        HabitPatch(name=" "),
        HabitPatch(end_date=date(2026, 12, 8)),
        HabitPatch(smallest_completion_unit=0),
        HabitPatch(cadence=Cadence.daily(target=2, target_unit="pages")),
    ):
        with pytest.raises(ValidationError):
            service.patch_habit(
                owner_id="owner-a",
                habit_id=habit.id,
                patch=patch,
                today=date(2026, 12, 9),
            )


def test_missing_habit_is_not_found(service: HabitService) -> None:
    with pytest.raises(NotFoundError):
        service.get_habit(owner_id="owner-a", habit_id="missing")


def test_resume_archive_and_duplicate_revision_paths(service: HabitService) -> None:
    today = date(2026, 12, 9)
    now = datetime(2026, 12, 9, 18, tzinfo=UTC)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=today,
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.PAUSE,
        now=now,
    )
    resumed = service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.RESUME,
        now=now + timedelta(hours=1),
    )
    repeated_resume = service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.RESUME,
        now=now + timedelta(hours=2),
    )
    archived = service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.ARCHIVE,
        now=now + timedelta(days=1),
    )
    repeated_archive = service.transition_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        transition=Transition.ARCHIVE,
        now=now + timedelta(days=2),
    )
    assert resumed.changed
    assert not repeated_resume.changed
    assert archived.changed
    assert not repeated_archive.changed

    effective_on = today + timedelta(days=7)
    patch = HabitPatch(
        cadence=Cadence.daily(target=20, target_unit="minutes"),
        cadence_effective_on=effective_on,
    )
    service.patch_habit(
        owner_id="owner-a",
        habit_id=habit.id,
        patch=patch,
        today=today,
    )
    with pytest.raises(ConflictError):
        service.patch_habit(
            owner_id="owner-a",
            habit_id=habit.id,
            patch=patch,
            today=today,
        )


def test_cadence_history_is_sorted_by_effective_date(service: HabitService) -> None:
    today = date(2026, 12, 9)
    habit = service.create_habit(
        owner_id="owner-a",
        name="Walk",
        start_date=today,
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    )
    for offset, target in ((20, 30), (10, 20)):
        service.patch_habit(
            owner_id="owner-a",
            habit_id=habit.id,
            patch=HabitPatch(
                cadence=Cadence.daily(target=target, target_unit="minutes"),
                cadence_effective_on=today + timedelta(days=offset),
            ),
            today=today,
        )

    history = service.cadence_history(owner_id="owner-a", habit_id=habit.id)

    assert [revision.effective_on for revision in history] == [
        today,
        today + timedelta(days=10),
        today + timedelta(days=20),
    ]
