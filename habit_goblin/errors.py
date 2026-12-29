"""Domain errors shared by HTTP, MCP, and worker adapters."""

from enum import StrEnum


class ErrorCode(StrEnum):
    """Stable machine-readable codes exposed by every transport."""

    CADENCE_TARGET_UNIT_REQUIRED = "cadence_target_unit_required"
    CADENCE_FREQUENCY_UNIT_INVALID = "cadence_frequency_unit_invalid"
    CADENCE_WEEKDAYS_INVALID = "cadence_weekdays_invalid"
    CADENCE_WEEKDAYS_REQUIRED = "cadence_weekdays_required"
    CADENCE_WEEKDAYS_NOT_ALLOWED = "cadence_weekdays_not_allowed"
    CADENCE_TARGET_INVALID = "cadence_target_invalid"
    HABIT_CREATE_INVALID = "habit_create_invalid"
    HABIT_IDEMPOTENCY_KEY_INVALID = "habit_idempotency_key_invalid"
    HABIT_IDEMPOTENCY_CONFLICT = "habit_idempotency_conflict"
    HABIT_NOT_FOUND = "habit_not_found"
    HABIT_FORBIDDEN = "habit_forbidden"
    HABIT_NAME_EMPTY = "habit_name_empty"
    HABIT_END_BEFORE_START = "habit_end_before_start"
    ARCHIVED_HABIT_CANNOT_PAUSE = "archived_habit_cannot_pause"
    ARCHIVED_HABIT_CANNOT_RESUME = "archived_habit_cannot_resume"
    CADENCE_PATCH_INCOMPLETE = "cadence_patch_incomplete"
    CADENCE_REVISION_NOT_FUTURE = "cadence_revision_not_future"
    CADENCE_REVISION_CONFLICT = "cadence_revision_conflict"
    SMALLEST_UNIT_INVALID = "smallest_unit_invalid"
    HABIT_CONCURRENT_UPDATE = "habit_concurrent_update"
    LIFECYCLE_TIMESTAMP_INVALID = "lifecycle_timestamp_invalid"
    LIFECYCLE_OUT_OF_ORDER = "lifecycle_out_of_order"
    EVENT_TIMESTAMP_INVALID = "event_timestamp_invalid"
    EVENT_QUANTITY_INVALID = "event_quantity_invalid"
    EVENT_MEASUREMENT_INVALID = "event_measurement_invalid"
    EVENT_NOT_FOUND = "event_not_found"
    EVENT_CONCURRENT_UPDATE = "event_concurrent_update"
    EVENT_IDEMPOTENCY_KEY_INVALID = "event_idempotency_key_invalid"
    EVENT_IDEMPOTENCY_CONFLICT = "event_idempotency_conflict"
    TIMEZONE_INVALID = "timezone_invalid"
    EVALUATION_CLOCK_INVALID = "evaluation_clock_invalid"
    REVIEW_ANSWER_INVALID = "review_answer_invalid"
    REVIEW_TIMESTAMP_INVALID = "review_timestamp_invalid"
    REVIEW_REVISION_REQUIRED = "review_revision_required"
    REVIEW_REVISION_NOT_ALLOWED = "review_revision_not_allowed"
    REVIEW_IDEMPOTENCY_KEY_INVALID = "review_idempotency_key_invalid"
    REVIEW_IDEMPOTENCY_CONFLICT = "review_idempotency_conflict"
    REVIEW_NOT_FOUND = "review_not_found"
    REMINDER_LOCAL_TIME_INVALID = "reminder_local_time_invalid"
    REMINDER_NOT_FOUND = "reminder_not_found"
    REMINDER_CONCURRENT_UPDATE = "reminder_concurrent_update"
    REMINDER_IDEMPOTENCY_KEY_INVALID = "reminder_idempotency_key_invalid"
    REMINDER_IDEMPOTENCY_CONFLICT = "reminder_idempotency_conflict"
    ADEPTHOOD_UNAVAILABLE = "adepthood_unavailable"
    MANAGED_IN_ADEPTHOOD = "managed_in_adepthood"
    EVENT_AMOUNT_REQUIRED = "amount_required"
    EVENT_UNIT_MISMATCH = "event_unit_mismatch"


class HabitGoblinError(Exception):
    """Base class for expected application failures."""


class ValidationError(HabitGoblinError):
    """The requested state would violate a domain invariant."""


class NotFoundError(HabitGoblinError):
    """The requested Habit identifier does not exist."""


class ForbiddenError(HabitGoblinError):
    """The authenticated owner does not own the requested Habit."""


class ConflictError(HabitGoblinError):
    """The requested transition conflicts with current state."""
