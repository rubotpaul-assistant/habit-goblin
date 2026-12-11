"""Authenticated FastAPI adapter over the shared Habit application service."""

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, date, datetime
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from habit_goblin.auth import InvalidOwnerTokenError, OwnerTokenCodec
from habit_goblin.domain import Cadence, HabitPatch, Transition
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
    ) -> dict[str, Any]:
        habit = service.create_habit(
            owner_id=owner_id,
            name=payload.name,
            intention=payload.intention,
            start_date=payload.start_date,
            smallest_completion_unit=payload.smallest_completion_unit,
            cadence=payload.cadence.to_domain(),
        )
        return _as_json(habit)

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

    return app
