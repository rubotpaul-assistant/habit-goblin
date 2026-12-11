"""Atomic experiment-review acceptance tests."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Thread
from unittest.mock import patch

import pytest

from habit_goblin.domain import (
    Cadence,
    ExperimentReview,
    HabitPatch,
    HabitState,
    ReviewDecision,
    ReviewIdempotencyRequest,
)
from habit_goblin.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from habit_goblin.repository import InMemoryHabitRepository, SqliteHabitRepository
from habit_goblin.service import HabitService


@pytest.fixture
def service() -> HabitService:
    """Create an isolated service for each review scenario."""
    return HabitService(InMemoryHabitRepository())


def _habit(service: HabitService) -> str:
    return service.create_habit(
        owner_id="owner-a",
        name="Morning walk",
        start_date=date(2026, 12, 1),
        cadence=Cadence.daily(target=10, target_unit="minutes"),
    ).id


@pytest.mark.parametrize(
    ("decision", "expected_state"),
    [
        (ReviewDecision.KEEP, HabitState.ACTIVE),
        (ReviewDecision.PAUSE, HabitState.PAUSED),
        (ReviewDecision.RELEASE, HabitState.ARCHIVED),
    ],
)
def test_review_persists_explicit_decision_and_only_its_effect(
    service: HabitService,
    decision: ReviewDecision,
    expected_state: HabitState,
) -> None:
    habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)

    review = service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="more energy",
        friction_answer="shoes by the door helped",
        decision=decision,
        reflection="Private words stay private.",
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key=f"review-{decision.value}",
    )

    assert review.decision is decision
    assert review.energy_answer == "more energy"
    assert review.friction_answer == "shoes by the door helped"
    assert review.reflection == "Private words stay private."
    assert service.get_habit(owner_id="owner-a", habit_id=habit_id).state is (
        expected_state
    )


def test_revise_applies_only_the_explicit_patch(service: HabitService) -> None:
    habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)

    service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="steady",
        friction_answer="duration was too ambitious",
        decision=ReviewDecision.REVISE,
        revision=HabitPatch(name="Short morning walk", smallest_completion_unit=0.5),
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key="review-revise",
    )

    habit = service.get_habit(owner_id="owner-a", habit_id=habit_id)
    assert habit.name == "Short morning walk"
    assert habit.smallest_completion_unit == 0.5
    assert habit.cadence == Cadence.daily(target=10, target_unit="minutes")


def test_invalid_revision_persists_neither_review_nor_mutation(
    service: HabitService,
) -> None:
    habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)

    with pytest.raises(ValidationError):
        service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="duration was too ambitious",
            decision=ReviewDecision.REVISE,
            revision=HabitPatch(name="   "),
            reviewed_at=reviewed_at,
            today=reviewed_at.date(),
            idempotency_key="invalid-revise",
        )

    assert not service.list_reviews(owner_id="owner-a", habit_id=habit_id)
    assert service.get_habit(owner_id="owner-a", habit_id=habit_id).name == (
        "Morning walk"
    )


def test_review_retry_replays_without_duplicate_effect(service: HabitService) -> None:
    habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    first = service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="steady",
        friction_answer="calendar helped",
        decision=ReviewDecision.PAUSE,
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key="retry-review",
    )
    replayed = service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="steady",
        friction_answer="calendar helped",
        decision=ReviewDecision.PAUSE,
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key="retry-review",
    )

    assert replayed.id == first.id
    assert replayed.replayed
    assert len(service.list_reviews(owner_id="owner-a", habit_id=habit_id)) == 1
    assert len(service.lifecycle_history(owner_id="owner-a", habit_id=habit_id)) == 1


def test_review_retry_rejects_changed_payload(service: HabitService) -> None:
    habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="steady",
        friction_answer="calendar helped",
        decision=ReviewDecision.KEEP,
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key="changed-review",
    )

    with pytest.raises(ConflictError, match="review_idempotency_conflict"):
        service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="drained",
            friction_answer="calendar helped",
            decision=ReviewDecision.KEEP,
            reviewed_at=reviewed_at + timedelta(minutes=1),
            today=reviewed_at.date(),
            idempotency_key="changed-review",
        )


def test_review_reads_are_scoped_to_the_owned_habit(service: HabitService) -> None:
    habit_id = _habit(service)
    other_habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    review = service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="steady",
        friction_answer="calendar helped",
        decision=ReviewDecision.KEEP,
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key="read-review",
    )

    assert (
        service.get_review(
            owner_id="owner-a",
            habit_id=habit_id,
            review_id=review.id,
        )
        == review
    )
    assert service.list_reviews(owner_id="owner-a", habit_id=habit_id) == [review]
    with pytest.raises(NotFoundError, match="review_not_found"):
        service.get_review(
            owner_id="owner-a",
            habit_id=other_habit_id,
            review_id=review.id,
        )
    with pytest.raises(NotFoundError, match="review_not_found"):
        service.get_review(
            owner_id="owner-a",
            habit_id=habit_id,
            review_id="missing-review",
        )
    with pytest.raises(ForbiddenError, match="habit_forbidden"):
        service.get_review(
            owner_id="owner-b",
            habit_id=habit_id,
            review_id=review.id,
        )


def test_clearing_reflection_cannot_be_undone_by_idempotent_replay(
    service: HabitService,
) -> None:
    habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    private_words = "Private words must stay deleted."
    created = service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="steady",
        friction_answer="calendar helped",
        decision=ReviewDecision.KEEP,
        reflection=private_words,
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key="clear-review",
    )

    cleared = service.clear_review_reflection(
        owner_id="owner-a",
        habit_id=habit_id,
        review_id=created.id,
    )
    replayed = service.review_experiment(
        owner_id="owner-a",
        habit_id=habit_id,
        energy_answer="steady",
        friction_answer="calendar helped",
        decision=ReviewDecision.KEEP,
        reflection=private_words,
        reviewed_at=reviewed_at,
        today=reviewed_at.date(),
        idempotency_key="clear-review",
    )

    assert cleared.reflection is None
    assert replayed.reflection is None
    assert replayed.replayed
    assert service.list_reviews(owner_id="owner-a", habit_id=habit_id) == [cleared]


def test_review_requires_structured_answers_and_offset_timestamp(
    service: HabitService,
) -> None:
    habit_id = _habit(service)

    with pytest.raises(ValidationError, match="review_answer_invalid"):
        service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer=" ",
            friction_answer="manageable",
            decision=ReviewDecision.KEEP,
            reviewed_at=datetime(2026, 12, 11, 6, tzinfo=UTC),
            today=date(2026, 12, 11),
            idempotency_key="blank-answer",
        )

    with pytest.raises(ValidationError, match="review_timestamp_invalid"):
        service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="manageable",
            decision=ReviewDecision.KEEP,
            reviewed_at=datetime(2026, 12, 11, 6),
            today=date(2026, 12, 11),
            idempotency_key="naive-time",
        )


def test_review_and_pause_effect_survive_sqlite_restart(tmp_path: Path) -> None:
    database = tmp_path / "reviews.sqlite3"
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        assert repository.get_review("missing-review") is None
        assert repository.clear_review_reflection("missing-review") is None
        habit_id = _habit(service)
        created = service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="calendar helped",
            decision=ReviewDecision.PAUSE,
            reflection="Sensitive reflection",
            reviewed_at=reviewed_at,
            today=reviewed_at.date(),
            idempotency_key="durable-review",
        )

    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        reviews = service.list_reviews(owner_id="owner-a", habit_id=habit_id)
        replayed = service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="calendar helped",
            decision=ReviewDecision.PAUSE,
            reflection="Sensitive reflection",
            reviewed_at=reviewed_at,
            today=reviewed_at.date(),
            idempotency_key="durable-review",
        )

        assert reviews == [created]
        assert replayed.id == created.id
        assert replayed.replayed
        assert (
            service.get_habit(owner_id="owner-a", habit_id=habit_id).state
            is HabitState.PAUSED
        )
        assert (
            len(service.lifecycle_history(owner_id="owner-a", habit_id=habit_id)) == 1
        )


def test_concurrent_sqlite_review_retries_apply_one_authoritative_effect(
    tmp_path: Path,
) -> None:
    """Serialize raced retries into one review and one lifecycle transition."""
    database = tmp_path / "concurrent-reviews.sqlite3"
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    with (
        SqliteHabitRepository(database) as first_repository,
        SqliteHabitRepository(database) as second_repository,
    ):
        first = HabitService(first_repository)
        second = HabitService(second_repository)
        habit_id = _habit(first)
        barrier = Barrier(2)

        def synchronize(
            replay_review: Callable[
                [ReviewIdempotencyRequest], ExperimentReview | None
            ],
        ) -> Callable[[ReviewIdempotencyRequest], ExperimentReview | None]:
            def synchronized_replay(
                request: ReviewIdempotencyRequest,
            ) -> ExperimentReview | None:
                replayed = replay_review(request)
                if replayed is None:
                    barrier.wait()
                return replayed

            return synchronized_replay

        reviews: list[ExperimentReview] = []
        errors: list[Exception] = []

        def review(service: HabitService) -> None:
            try:
                reviews.append(
                    service.review_experiment(
                        owner_id="owner-a",
                        habit_id=habit_id,
                        energy_answer="steady",
                        friction_answer="calendar helped",
                        decision=ReviewDecision.PAUSE,
                        reviewed_at=reviewed_at,
                        today=reviewed_at.date(),
                        idempotency_key="concurrent-review",
                    )
                )
            except Exception as error:  # pragma: no cover - asserted below
                errors.append(error)

        with (
            patch.object(
                first_repository,
                "replay_review",
                synchronize(first_repository.replay_review),
            ),
            patch.object(
                second_repository,
                "replay_review",
                synchronize(second_repository.replay_review),
            ),
        ):
            threads = [
                Thread(target=review, args=(service,)) for service in (first, second)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert not errors
        assert len(reviews) == 2
        assert len({review.id for review in reviews}) == 1
        assert sorted(review.replayed for review in reviews) == [False, True]
        assert len(first.list_reviews(owner_id="owner-a", habit_id=habit_id)) == 1
        assert len(first.lifecycle_history(owner_id="owner-a", habit_id=habit_id)) == 1
        assert first.get_habit(owner_id="owner-a", habit_id=habit_id).state is (
            HabitState.PAUSED
        )


def test_raced_identical_revision_replays_after_effect_conflict(tmp_path: Path) -> None:
    """Replay when the winning request commits before effect calculation."""
    database = tmp_path / "raced-review-revision.sqlite3"
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    today = reviewed_at.date()
    revision = HabitPatch(
        cadence=Cadence.daily(target=20, target_unit="minutes"),
        cadence_effective_on=today + timedelta(days=1),
    )
    with (
        SqliteHabitRepository(database) as first_repository,
        SqliteHabitRepository(database) as second_repository,
    ):
        first = HabitService(first_repository)
        second = HabitService(second_repository)
        habit_id = _habit(first)
        second_replayed = Event()
        first_committed = Event()
        original_replay = second_repository.replay_review

        def delayed_replay(
            request: ReviewIdempotencyRequest,
        ) -> ExperimentReview | None:
            replayed = original_replay(request)
            if replayed is None:
                second_replayed.set()
                assert first_committed.wait(timeout=5)
            return replayed

        results: list[ExperimentReview] = []
        errors: list[Exception] = []

        def run_second() -> None:
            try:
                results.append(
                    second.review_experiment(
                        owner_id="owner-a",
                        habit_id=habit_id,
                        energy_answer="steady",
                        friction_answer="calendar helped",
                        decision=ReviewDecision.REVISE,
                        revision=revision,
                        reviewed_at=reviewed_at,
                        today=today,
                        idempotency_key="raced-revision",
                    )
                )
            except Exception as error:  # pragma: no cover - asserted below
                errors.append(error)

        with patch.object(second_repository, "replay_review", delayed_replay):
            thread = Thread(target=run_second)
            thread.start()
            assert second_replayed.wait(timeout=5)
            results.append(
                first.review_experiment(
                    owner_id="owner-a",
                    habit_id=habit_id,
                    energy_answer="steady",
                    friction_answer="calendar helped",
                    decision=ReviewDecision.REVISE,
                    revision=revision,
                    reviewed_at=reviewed_at,
                    today=today,
                    idempotency_key="raced-revision",
                )
            )
            first_committed.set()
            thread.join(timeout=5)

        assert not thread.is_alive()
        assert not errors
        assert len(results) == 2
        assert len({review.id for review in results}) == 1
        assert sorted(review.replayed for review in results) == [False, True]
        assert len(first.list_reviews(owner_id="owner-a", habit_id=habit_id)) == 1
        assert len(first.cadence_history(owner_id="owner-a", habit_id=habit_id)) == 2


def test_sqlite_revision_and_future_cadence_commit_with_review(tmp_path: Path) -> None:
    database = tmp_path / "review-revision.sqlite3"
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    revised_cadence = Cadence.weekly(
        target=3,
        target_unit="walks",
        days_of_week=("Mon", "Wed", "Fri"),
    )
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit_id = _habit(service)
        service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="daily was too frequent",
            decision=ReviewDecision.REVISE,
            revision=HabitPatch(
                name="Three walks",
                cadence=revised_cadence,
                cadence_effective_on=date(2026, 12, 15),
            ),
            reviewed_at=reviewed_at,
            today=reviewed_at.date(),
            idempotency_key="durable-revision",
        )

        assert (
            service.get_habit(owner_id="owner-a", habit_id=habit_id).name
            == "Three walks"
        )
        assert [
            item.cadence
            for item in service.cadence_history(owner_id="owner-a", habit_id=habit_id)
        ] == [Cadence.daily(target=10, target_unit="minutes"), revised_cadence]


def test_sqlite_reflection_clear_survives_restart_and_erases_bytes(
    tmp_path: Path,
) -> None:
    database = tmp_path / "review-clear.sqlite3"
    private_words = "sensitive-review-reflection-72c4"
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)
    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        habit_id = _habit(service)
        review = service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="calendar helped",
            decision=ReviewDecision.KEEP,
            reflection=private_words,
            reviewed_at=reviewed_at,
            today=reviewed_at.date(),
            idempotency_key="durable-clear",
        )
        service.clear_review_reflection(
            owner_id="owner-a",
            habit_id=habit_id,
            review_id=review.id,
        )

    with SqliteHabitRepository(database) as repository:
        service = HabitService(repository)
        loaded = service.get_review(
            owner_id="owner-a",
            habit_id=habit_id,
            review_id=review.id,
        )
        assert loaded.reflection is None

    assert private_words.encode() not in database.read_bytes()


def test_review_rejects_revision_on_a_non_revise_decision(
    service: HabitService,
) -> None:
    habit_id = _habit(service)
    reviewed_at = datetime(2026, 12, 11, 6, tzinfo=UTC)

    with pytest.raises(ValidationError, match="review_revision_not_allowed"):
        service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="manageable",
            decision=ReviewDecision.KEEP,
            revision=HabitPatch(name="Unexpected"),
            reviewed_at=reviewed_at,
            today=reviewed_at.date(),
            idempotency_key="invalid-keep-patch",
        )

    with pytest.raises(ValidationError, match="review_revision_required"):
        service.review_experiment(
            owner_id="owner-a",
            habit_id=habit_id,
            energy_answer="steady",
            friction_answer="manageable",
            decision=ReviewDecision.REVISE,
            revision=HabitPatch(),
            reviewed_at=reviewed_at,
            today=reviewed_at.date(),
            idempotency_key="empty-revise-patch",
        )
