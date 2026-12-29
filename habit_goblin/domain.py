"""Transport-agnostic Habit Goblin domain values and entities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC
from enum import StrEnum
from math import isfinite
from typing import TYPE_CHECKING

from habit_goblin.errors import ErrorCode, ValidationError

if TYPE_CHECKING:
    from datetime import date, datetime, time

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _validate_cadence_units(*, target_unit: str, frequency_unit: str) -> None:
    if not target_unit.strip():
        raise ValidationError(ErrorCode.CADENCE_TARGET_UNIT_REQUIRED)
    if frequency_unit not in {"per_day", "per_week"}:
        raise ValidationError(ErrorCode.CADENCE_FREQUENCY_UNIT_INVALID)


def _validate_cadence_days(
    *, frequency_unit: str, days_of_week: tuple[str, ...]
) -> None:
    invalid = set(days_of_week).difference(WEEKDAYS)
    if invalid or len(set(days_of_week)) != len(days_of_week):
        raise ValidationError(ErrorCode.CADENCE_WEEKDAYS_INVALID)
    if frequency_unit == "per_week" and not days_of_week:
        raise ValidationError(ErrorCode.CADENCE_WEEKDAYS_REQUIRED)
    if frequency_unit == "per_day" and days_of_week:
        raise ValidationError(ErrorCode.CADENCE_WEEKDAYS_NOT_ALLOWED)


def _normalized_event_timestamp(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValidationError(ErrorCode.EVENT_TIMESTAMP_INVALID)
    return value.astimezone(UTC)


def _validate_event_measurement(*, quantity: float | None, unit: str | None) -> None:
    if quantity is not None and (not isfinite(quantity) or quantity <= 0):
        raise ValidationError(ErrorCode.EVENT_QUANTITY_INVALID)
    has_quantity = quantity is not None
    has_unit = unit is not None and bool(unit.strip())
    if has_quantity != has_unit or (unit is not None and not has_unit):
        raise ValidationError(ErrorCode.EVENT_MEASUREMENT_INVALID)


class HabitState(StrEnum):
    """User-controlled lifecycle states."""

    ACTIVE = "active"
    PAUSED = "paused"
    ARCHIVED = "archived"


class Transition(StrEnum):
    """Explicit lifecycle commands."""

    PAUSE = "pause"
    RESUME = "resume"
    ARCHIVE = "archive"


class EventKind(StrEnum):
    """Explicit Habit observations; absent days never create events."""

    COMPLETION = "completion"
    PARTIAL = "partial"
    INTENTIONAL_REST = "intentional_rest"
    SKIP = "skip"
    MISS = "miss"


class EventOperation(StrEnum):
    """Mutation namespaces for owner-scoped idempotency receipts."""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class ReminderOperation(StrEnum):
    """Mutation namespaces for owner-scoped reminder retries."""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class ReviewDecision(StrEnum):
    """An owner's explicit conclusion after reviewing one experiment."""

    KEEP = "keep"
    REVISE = "revise"
    PAUSE = "pause"
    RELEASE = "release"


class DueRule(StrEnum):
    """Stable explanations for one Habit on one local calendar date."""

    DAILY = "daily_cadence"
    WEEKLY_WEEKDAY = "weekly_scheduled_weekday"
    WEEKLY_OFF_DAY = "weekly_unscheduled_weekday"
    BEFORE_START = "before_start_date"
    AFTER_END = "after_end_date"
    PAUSED = "paused"
    ARCHIVED = "archived"
    # For a linked person Adepthood decides, and these say what it decided.
    ADEPTHOOD_DONE = "adepthood_done"
    ADEPTHOOD_PARTLY = "adepthood_partly"
    ADEPTHOOD_OPEN = "adepthood_open"
    ADEPTHOOD_NOT_DUE = "adepthood_not_due"
    ADEPTHOOD_LIMIT = "adepthood_limit"


class UnsetType:
    """Sentinel type distinguishing an omitted patch field from explicit null."""

    __slots__ = ()


UNSET = UnsetType()


@dataclass(frozen=True, slots=True)
class Cadence:
    """A complete recurrence snapshot, independent of any transport."""

    target: float
    target_unit: str
    frequency_unit: str
    days_of_week: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isfinite(self.target) or self.target <= 0:
            raise ValidationError(ErrorCode.CADENCE_TARGET_INVALID)
        _validate_cadence_units(
            target_unit=self.target_unit,
            frequency_unit=self.frequency_unit,
        )
        _validate_cadence_days(
            frequency_unit=self.frequency_unit,
            days_of_week=self.days_of_week,
        )

    @classmethod
    def daily(cls, *, target: float, target_unit: str) -> Cadence:
        """Build a daily cadence."""
        return cls(target=target, target_unit=target_unit, frequency_unit="per_day")

    @classmethod
    def weekly(
        cls,
        *,
        target: float,
        target_unit: str,
        days_of_week: tuple[str, ...],
    ) -> Cadence:
        """Build a weekly cadence with explicit local weekdays."""
        return cls(
            target=target,
            target_unit=target_unit,
            frequency_unit="per_week",
            days_of_week=days_of_week,
        )


@dataclass(slots=True)
class Habit:
    """The Habit Goblin system-of-record entity."""

    id: str
    owner_id: str
    name: str
    start_date: date
    cadence: Cadence
    intention: str | None = None
    end_date: date | None = None
    review_date: date | None = None
    smallest_completion_unit: float = 1.0
    state: HabitState = HabitState.ACTIVE
    paused_at: datetime | None = None
    archived_at: datetime | None = None
    integration_metadata: dict[str, str] = field(default_factory=dict)
    version: int = 0


@dataclass(frozen=True, slots=True)
class HabitPatch:
    """Validated fields that may change after creation."""

    name: str | UnsetType | None = UNSET
    intention: str | UnsetType | None = UNSET
    end_date: date | UnsetType | None = UNSET
    review_date: date | UnsetType | None = UNSET
    smallest_completion_unit: float | UnsetType | None = UNSET
    cadence: Cadence | UnsetType | None = UNSET
    cadence_effective_on: date | UnsetType | None = UNSET


@dataclass(frozen=True, slots=True)
class CadenceRevision:
    """One effective-dated cadence snapshot."""

    habit_id: str
    effective_on: date
    cadence: Cadence


@dataclass(frozen=True, slots=True)
class LifecycleEvent:
    """One real lifecycle transition."""

    id: str
    habit_id: str
    transition: Transition
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class HabitEvent:
    """One owner-authored observation at an explicit effective instant."""

    id: str
    owner_id: str
    habit_id: str
    kind: EventKind
    occurred_at: datetime
    created_at: datetime
    quantity: float | None = None
    unit: str | None = None
    note: str | None = None
    version: int = 0
    replayed: bool = field(default=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "occurred_at",
            _normalized_event_timestamp(self.occurred_at),
        )
        object.__setattr__(
            self,
            "created_at",
            _normalized_event_timestamp(self.created_at),
        )
        _validate_event_measurement(quantity=self.quantity, unit=self.unit)


@dataclass(frozen=True, slots=True)
class EventPatch:
    """Correctable event fields with explicit sensitive-note clearing."""

    kind: EventKind | UnsetType = UNSET
    occurred_at: datetime | UnsetType = UNSET
    quantity: float | UnsetType | None = UNSET
    unit: str | UnsetType | None = UNSET
    note: str | UnsetType | None = UNSET


@dataclass(frozen=True, slots=True)
class IdempotencyRequest:
    """A payload fingerprint scoped to one owner and mutation operation."""

    owner_id: str
    operation: EventOperation
    key: str
    request_hash: str


@dataclass(frozen=True, slots=True)
class HabitCreateIdempotencyRequest:
    """One owner-scoped Habit creation retry fingerprint."""

    owner_id: str
    key: str
    request_hash: str


@dataclass(frozen=True, slots=True)
class EventDeletionReceipt:
    """Durable proof that an idempotent delete completed."""

    event_id: str
    deleted: bool = True
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class OwnerErasureReceipt:
    """Content-free proof of the rows removed for one authenticated owner."""

    rows_erased: int


@dataclass(frozen=True, slots=True)
class HabitExportRecord:
    """One Habit and every authoritative child record retained for it."""

    habit: Habit
    cadence_history: tuple[CadenceRevision, ...]
    lifecycle_history: tuple[LifecycleEvent, ...]
    events: tuple[HabitEvent, ...]
    reviews: tuple[ExperimentReview, ...]
    reminders: tuple[Reminder, ...]


@dataclass(frozen=True, slots=True)
class OwnerDataExport:
    """Portable, owner-scoped snapshot of Habit Goblin's retained domain data."""

    format: str
    format_version: int
    habits: tuple[HabitExportRecord, ...]


@dataclass(frozen=True, slots=True)
class ExperimentReview:
    """Owner-authored answers and the explicit decision applied with them."""

    id: str
    owner_id: str
    habit_id: str
    energy_answer: str
    friction_answer: str
    decision: ReviewDecision
    reviewed_at: datetime
    reflection: str | None = None
    replayed: bool = field(default=False, compare=False)

    def __post_init__(self) -> None:
        if self.reviewed_at.utcoffset() is None:
            raise ValidationError(ErrorCode.REVIEW_TIMESTAMP_INVALID)
        object.__setattr__(self, "reviewed_at", self.reviewed_at.astimezone(UTC))


@dataclass(frozen=True, slots=True)
class ReviewIdempotencyRequest:
    """One owner-scoped review retry fingerprint."""

    owner_id: str
    key: str
    request_hash: str


@dataclass(frozen=True, slots=True)
class Reminder:
    """One local wall-clock reminder owned by Habit Goblin."""

    id: str
    owner_id: str
    habit_id: str
    local_time: time
    timezone: str
    version: int = 0
    replayed: bool = field(default=False, compare=False)

    def __post_init__(self) -> None:
        if self.local_time.tzinfo is not None:
            raise ValidationError(ErrorCode.REMINDER_LOCAL_TIME_INVALID)


@dataclass(frozen=True, slots=True)
class ReminderPatch:
    """Mutable reminder schedule fields with omission semantics."""

    local_time: time | UnsetType = UNSET
    timezone: str | UnsetType = UNSET


@dataclass(frozen=True, slots=True)
class ReminderIdempotencyRequest:
    """One owner-scoped reminder mutation fingerprint."""

    owner_id: str
    operation: ReminderOperation
    key: str
    request_hash: str


@dataclass(frozen=True, slots=True)
class ReminderDeletionReceipt:
    """Durable proof that an idempotent reminder deletion completed."""

    reminder_id: str
    deleted: bool = True
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class ReminderDispatch:
    """One reminder occurrence eligible for idempotent external dispatch."""

    reminder: Reminder
    habit: Habit
    scheduled_for: datetime


@dataclass(frozen=True, slots=True)
class ReminderDispatchEvaluation:
    """Owner-scoped reminder occurrences due at one trusted UTC instant."""

    evaluated_at: datetime
    dispatches: tuple[ReminderDispatch, ...]


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """Transition result including idempotency information."""

    habit: Habit
    changed: bool


@dataclass(frozen=True, slots=True)
class HabitDueEvaluation:
    """Due decision and explicit observations for one owned Habit."""

    habit: Habit
    cadence: Cadence
    due: bool
    rule: DueRule
    explanation: str
    observations: tuple[HabitEvent, ...]


@dataclass(frozen=True, slots=True)
class TodayEvaluation:
    """Owner-scoped Habit decisions for one validated local date."""

    evaluated_at: datetime
    local_date: date
    timezone: str
    habits: tuple[HabitDueEvaluation, ...]


@dataclass(frozen=True, slots=True)
class CompletionHistory:
    """When one habit was completed, oldest first.

    Each entry is a moment, or a plain date where only the day is known.
    """

    name: str
    done: tuple[date, ...]
