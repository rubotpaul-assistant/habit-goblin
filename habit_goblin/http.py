"""Authenticated FastAPI adapter over the shared Habit application service."""

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from habit_goblin.auth import InvalidOwnerTokenError, OwnerTokenCodec
from habit_goblin.domain import (
    Cadence,
    EventKind,
    EventPatch,
    HabitPatch,
    ReminderPatch,
    ReviewDecision,
    Transition,
)
from habit_goblin.errors import (
    ConflictError,
    ForbiddenError,
    HabitGoblinError,
    NotFoundError,
    ValidationError,
)
from habit_goblin.service import HabitService


class CadenceInput(BaseModel):
    """Transport schema for a complete cadence snapshot."""

    model_config = ConfigDict(extra="forbid")
    target: float = Field(gt=0, allow_inf_nan=False)
    target_unit: str = Field(min_length=1, max_length=100)
    frequency_unit: str
    days_of_week: tuple[str, ...] = ()

    def to_domain(self) -> Cadence:
        """Convert validated transport data to a domain value."""
        return Cadence(**self.model_dump())


class HabitCreateInput(BaseModel):
    """Create request without a caller-controlled owner field."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    intention: str | None = None
    start_date: date
    smallest_completion_unit: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    cadence: CadenceInput


class HabitPatchInput(BaseModel):
    """Editable Habit fields and optional effective-dated cadence."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=255)
    intention: str | None = None
    end_date: date | None = None
    review_date: date | None = None
    smallest_completion_unit: float | None = Field(default=None, gt=0)
    cadence: CadenceInput | None = None
    cadence_effective_on: date | None = None

    def to_domain(self) -> HabitPatch:
        """Convert validated transport data to a domain patch."""
        values = self.model_dump(exclude={"cadence"}, exclude_unset=True)
        if "cadence" in self.model_fields_set:
            values["cadence"] = (
                self.cadence.to_domain() if self.cadence is not None else None
            )
        return HabitPatch(**values)


class TransitionInput(BaseModel):
    """Timestamp for an explicit lifecycle transition."""

    model_config = ConfigDict(extra="forbid")
    occurred_at: datetime


class EventCreateInput(BaseModel):
    """Caller-authored facts for one effective-time observation."""

    model_config = ConfigDict(extra="forbid")
    kind: EventKind
    occurred_at: datetime
    quantity: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    unit: str | None = Field(default=None, min_length=1, max_length=100)
    note: str | None = None


class EventPatchInput(BaseModel):
    """Correctable event facts guarded by an optimistic version."""

    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)
    kind: EventKind | None = None
    occurred_at: datetime | None = None
    quantity: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    unit: str | None = Field(default=None, min_length=1, max_length=100)
    note: str | None = None

    @field_validator("kind", "occurred_at", mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        """Keep non-nullable domain facts non-null when explicitly patched."""
        if value is None:
            msg = "field may be omitted but may not be null"
            raise ValueError(msg)
        return value

    def to_domain(self) -> EventPatch:
        """Convert only caller-supplied fields to a domain patch."""
        values = self.model_dump(exclude={"expected_version"}, exclude_unset=True)
        return EventPatch(**values)


class EventDeleteInput(BaseModel):
    """Optimistic version required to delete one event."""

    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)


class ReviewCreateInput(BaseModel):
    """Structured experiment review plus its caller-chosen decision."""

    model_config = ConfigDict(extra="forbid")
    energy_answer: str
    friction_answer: str
    decision: ReviewDecision
    reviewed_at: datetime
    reflection: str | None = None
    revision: HabitPatchInput | None = None


class ReminderCreateInput(BaseModel):
    """Portable local wall-clock schedule for one owned Habit."""

    model_config = ConfigDict(extra="forbid")
    local_time: time
    timezone: str = Field(min_length=1, max_length=100)


class ReminderPatchInput(BaseModel):
    """Editable reminder schedule guarded by an optimistic version."""

    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)
    local_time: time | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("local_time", "timezone", mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        """Keep schedule fields non-null when explicitly patched."""
        if value is None:
            msg = "field may be omitted but may not be null"
            raise ValueError(msg)
        return value

    def to_domain(self) -> ReminderPatch:
        """Convert only caller-supplied schedule fields to a domain patch."""
        values = self.model_dump(exclude={"expected_version"}, exclude_unset=True)
        return ReminderPatch(**values)


class ReminderDeleteInput(BaseModel):
    """Optimistic version required to delete one reminder."""

    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)


class TodayQuery(BaseModel):
    """Trusted calendar context for owner-scoped due evaluation."""

    model_config = ConfigDict(extra="forbid")
    timezone: str = Field(min_length=1, max_length=100)
    local_date: date | None = None


def _status_for(error: HabitGoblinError) -> HTTPStatus:
    if isinstance(error, NotFoundError):
        return HTTPStatus.NOT_FOUND
    if isinstance(error, ForbiddenError):
        return HTTPStatus.FORBIDDEN
    if isinstance(error, ConflictError):
        return HTTPStatus.CONFLICT
    if isinstance(error, ValidationError):
        return HTTPStatus.UNPROCESSABLE_ENTITY
    return HTTPStatus.INTERNAL_SERVER_ERROR


def _as_json(value: Any) -> dict[str, Any]:
    return asdict(value)


def create_app(
    *,
    service: HabitService,
    tokens: OwnerTokenCodec,
    readiness: Callable[[], bool] = lambda: True,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    """Build the HTTP adapter with injected domain service and token verifier."""
    app = FastAPI(title="Orange Habit Goblin", version="0.1.0")

    def authenticated_owner(
        authorization: Annotated[str | None, Header()] = None,
    ) -> str:
        if authorization is None or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail="owner_token_required",
            )
        try:
            return tokens.verify(authorization.removeprefix("Bearer "))
        except InvalidOwnerTokenError as error:
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail="owner_token_invalid",
            ) from error

    owner = Depends(authenticated_owner)

    def required_idempotency_key(
        idempotency_key: Annotated[
            str | None,
            Header(alias="Idempotency-Key"),
        ] = None,
    ) -> str:
        if idempotency_key is None:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail="event_idempotency_key_required",
            )
        return idempotency_key

    event_key = Depends(required_idempotency_key)

    def required_review_idempotency_key(
        idempotency_key: Annotated[
            str | None,
            Header(alias="Idempotency-Key"),
        ] = None,
    ) -> str:
        if idempotency_key is None:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail="review_idempotency_key_required",
            )
        return idempotency_key

    review_key = Depends(required_review_idempotency_key)

    def required_reminder_idempotency_key(
        idempotency_key: Annotated[
            str | None,
            Header(alias="Idempotency-Key"),
        ] = None,
    ) -> str:
        if idempotency_key is None:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail="reminder_idempotency_key_required",
            )
        return idempotency_key

    reminder_key = Depends(required_reminder_idempotency_key)

    @app.exception_handler(HabitGoblinError)
    async def domain_error_handler(
        _request: Request[Any],
        error: HabitGoblinError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=_status_for(error),
            content={"detail": str(error)},
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        is_ready = readiness()
        return JSONResponse(
            status_code=HTTPStatus.OK if is_ready else HTTPStatus.SERVICE_UNAVAILABLE,
            content={"status": "ready" if is_ready else "not_ready"},
        )

    @app.post("/v1/habits", status_code=HTTPStatus.CREATED)
    def create_habit(
        payload: HabitCreateInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        habit = service.create_habit(
            owner_id=owner_id,
            name=payload.name,
            intention=payload.intention,
            start_date=payload.start_date,
            smallest_completion_unit=payload.smallest_completion_unit,
            cadence=payload.cadence.to_domain(),
            idempotency_key=idempotency_key,
        )
        return _as_json(habit)

    @app.get("/v1/habits")
    def list_habits(owner_id: Annotated[str, owner]) -> list[dict[str, Any]]:
        return [_as_json(habit) for habit in service.list_habits(owner_id=owner_id)]

    @app.get("/v1/export")
    def export_owner_data(owner_id: Annotated[str, owner]) -> dict[str, Any]:
        """Export the token subject's complete authoritative Habit data."""
        return _as_json(service.export_owner_data(owner_id=owner_id))

    @app.delete("/v1/account")
    def erase_owner_data(owner_id: Annotated[str, owner]) -> dict[str, Any]:
        """Erase every authoritative record belonging to the token subject."""
        return _as_json(service.erase_owner_data(owner_id=owner_id))

    @app.get("/v1/habits/today")
    def today(
        query: Annotated[TodayQuery, Query()],
        owner_id: Annotated[str, owner],
    ) -> dict[str, Any]:
        return _as_json(
            service.today(
                owner_id=owner_id,
                timezone=query.timezone,
                local_date=query.local_date,
            )
        )

    @app.get("/v1/reminders/due")
    def reminders_due(owner_id: Annotated[str, owner]) -> dict[str, Any]:
        return _as_json(service.reminders_due(owner_id=owner_id))

    @app.get("/v1/habits/{habit_id}")
    def get_habit(habit_id: str, owner_id: Annotated[str, owner]) -> dict[str, Any]:
        return _as_json(service.get_habit(owner_id=owner_id, habit_id=habit_id))

    @app.patch("/v1/habits/{habit_id}")
    def patch_habit(
        habit_id: str,
        payload: HabitPatchInput,
        owner_id: Annotated[str, owner],
    ) -> dict[str, Any]:
        habit = service.patch_habit(
            owner_id=owner_id,
            habit_id=habit_id,
            patch=payload.to_domain(),
            today=datetime.now(UTC).date(),
        )
        return _as_json(habit)

    @app.post("/v1/habits/{habit_id}/transitions/{transition}")
    def transition_habit(
        habit_id: str,
        transition: Transition,
        payload: TransitionInput,
        owner_id: Annotated[str, owner],
    ) -> dict[str, Any]:
        result = service.transition_habit(
            owner_id=owner_id,
            habit_id=habit_id,
            transition=transition,
            now=payload.occurred_at,
        )
        return _as_json(result)

    @app.get("/v1/habits/{habit_id}/cadence-history")
    def cadence_history(
        habit_id: str,
        owner_id: Annotated[str, owner],
    ) -> list[dict[str, Any]]:
        return [
            _as_json(item)
            for item in service.cadence_history(owner_id=owner_id, habit_id=habit_id)
        ]

    @app.get("/v1/habits/{habit_id}/lifecycle-history")
    def lifecycle_history(
        habit_id: str,
        owner_id: Annotated[str, owner],
    ) -> list[dict[str, Any]]:
        return [
            _as_json(item)
            for item in service.lifecycle_history(owner_id=owner_id, habit_id=habit_id)
        ]

    @app.post("/v1/habits/{habit_id}/reviews", status_code=HTTPStatus.CREATED)
    def create_review(
        habit_id: str,
        payload: ReviewCreateInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str, review_key],
    ) -> dict[str, Any]:
        review = service.review_experiment(
            owner_id=owner_id,
            habit_id=habit_id,
            energy_answer=payload.energy_answer,
            friction_answer=payload.friction_answer,
            decision=payload.decision,
            reflection=payload.reflection,
            revision=(
                payload.revision.to_domain() if payload.revision is not None else None
            ),
            reviewed_at=payload.reviewed_at,
            today=clock().astimezone(UTC).date(),
            idempotency_key=idempotency_key,
        )
        return _as_json(review)

    @app.get("/v1/habits/{habit_id}/reviews")
    def list_reviews(
        habit_id: str,
        owner_id: Annotated[str, owner],
    ) -> list[dict[str, Any]]:
        return [
            _as_json(item)
            for item in service.list_reviews(owner_id=owner_id, habit_id=habit_id)
        ]

    @app.get("/v1/habits/{habit_id}/reviews/{review_id}")
    def get_review(
        habit_id: str,
        review_id: str,
        owner_id: Annotated[str, owner],
    ) -> dict[str, Any]:
        return _as_json(
            service.get_review(
                owner_id=owner_id,
                habit_id=habit_id,
                review_id=review_id,
            )
        )

    @app.delete("/v1/habits/{habit_id}/reviews/{review_id}/reflection")
    def clear_review_reflection(
        habit_id: str,
        review_id: str,
        owner_id: Annotated[str, owner],
    ) -> dict[str, Any]:
        return _as_json(
            service.clear_review_reflection(
                owner_id=owner_id,
                habit_id=habit_id,
                review_id=review_id,
            )
        )

    @app.post(
        "/v1/habits/{habit_id}/reminders",
        status_code=HTTPStatus.CREATED,
    )
    def create_reminder(
        habit_id: str,
        payload: ReminderCreateInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str, reminder_key],
    ) -> dict[str, Any]:
        return _as_json(
            service.create_reminder(
                owner_id=owner_id,
                habit_id=habit_id,
                local_time=payload.local_time,
                timezone=payload.timezone,
                idempotency_key=idempotency_key,
            )
        )

    @app.get("/v1/habits/{habit_id}/reminders")
    def list_reminders(
        habit_id: str,
        owner_id: Annotated[str, owner],
    ) -> list[dict[str, Any]]:
        return [
            _as_json(item)
            for item in service.list_reminders(
                owner_id=owner_id,
                habit_id=habit_id,
            )
        ]

    @app.patch("/v1/habits/{habit_id}/reminders/{reminder_id}")
    def update_reminder(
        habit_id: str,
        reminder_id: str,
        payload: ReminderPatchInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str, reminder_key],
    ) -> dict[str, Any]:
        return _as_json(
            service.update_reminder(
                owner_id=owner_id,
                habit_id=habit_id,
                reminder_id=reminder_id,
                expected_version=payload.expected_version,
                patch=payload.to_domain(),
                idempotency_key=idempotency_key,
            )
        )

    @app.delete("/v1/habits/{habit_id}/reminders/{reminder_id}")
    def delete_reminder(
        habit_id: str,
        reminder_id: str,
        payload: ReminderDeleteInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str, reminder_key],
    ) -> dict[str, Any]:
        return _as_json(
            service.delete_reminder(
                owner_id=owner_id,
                habit_id=habit_id,
                reminder_id=reminder_id,
                expected_version=payload.expected_version,
                idempotency_key=idempotency_key,
            )
        )

    @app.post("/v1/habits/{habit_id}/events", status_code=HTTPStatus.CREATED)
    def create_event(
        habit_id: str,
        payload: EventCreateInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str, event_key],
    ) -> dict[str, Any]:
        event = service.create_event(
            owner_id=owner_id,
            habit_id=habit_id,
            kind=payload.kind,
            occurred_at=payload.occurred_at,
            created_at=datetime.now(UTC),
            quantity=payload.quantity,
            unit=payload.unit,
            note=payload.note,
            idempotency_key=idempotency_key,
        )
        return _as_json(event)

    @app.get("/v1/habits/{habit_id}/events")
    def list_events(
        habit_id: str,
        owner_id: Annotated[str, owner],
    ) -> list[dict[str, Any]]:
        return [
            _as_json(item)
            for item in service.list_events(owner_id=owner_id, habit_id=habit_id)
        ]

    @app.patch("/v1/habits/{habit_id}/events/{event_id}")
    def update_event(
        habit_id: str,
        event_id: str,
        payload: EventPatchInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str, event_key],
    ) -> dict[str, Any]:
        event = service.update_event(
            owner_id=owner_id,
            habit_id=habit_id,
            event_id=event_id,
            expected_version=payload.expected_version,
            patch=payload.to_domain(),
            idempotency_key=idempotency_key,
        )
        return _as_json(event)

    @app.delete("/v1/habits/{habit_id}/events/{event_id}")
    def delete_event(
        habit_id: str,
        event_id: str,
        payload: EventDeleteInput,
        owner_id: Annotated[str, owner],
        idempotency_key: Annotated[str, event_key],
    ) -> dict[str, Any]:
        receipt = service.delete_event(
            owner_id=owner_id,
            habit_id=habit_id,
            event_id=event_id,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
        )
        return _as_json(receipt)

    return app
