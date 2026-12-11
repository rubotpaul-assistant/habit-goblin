"""Runtime composition and deployable entry point for Habit Goblin."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import keyring
import uvicorn

from habit_goblin.auth import OwnerTokenCodec
from habit_goblin.http import create_app
from habit_goblin.repository import SqliteHabitRepository
from habit_goblin.service import HabitService

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from fastapi import FastAPI

_DATABASE_VARIABLE = "HABIT_GOBLIN_DATABASE"
_KEYRING_SERVICE = "habit-goblin"
_KEYRING_USERNAME = "owner-token-signing-key"
_KEYRING_MISSING = "owner token signing key not found in OS keyring"


def _required(environment: Mapping[str, str], variable: str) -> str:
    value = environment.get(variable, "").strip()
    if not value:
        raise ValueError(f"{variable} is required")
    return value


@dataclass(frozen=True)
class RuntimeConfig:
    """Validated process configuration for service-owned runtime resources."""

    database: Path
    token_secret: bytes
    token_issuer: str
    token_audience: str

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str],
        *,
        credential_reader: Callable[[str, str], str | None] = keyring.get_password,
    ) -> RuntimeConfig:
        """Load process settings and retrieve the signing key from OS keyring."""
        database = Path(_required(environment, _DATABASE_VARIABLE))
        stored_secret = credential_reader(_KEYRING_SERVICE, _KEYRING_USERNAME)
        if not stored_secret:
            raise ValueError(_KEYRING_MISSING)
        issuer = environment.get("HABIT_GOBLIN_TOKEN_ISSUER", "habit-goblin")
        audience = environment.get("HABIT_GOBLIN_TOKEN_AUDIENCE", "habit-goblin")
        return cls(
            database=database,
            token_secret=stored_secret.encode(),
            token_issuer=issuer,
            token_audience=audience,
        )

    def token_codec(self) -> OwnerTokenCodec:
        """Build the shared verifier used by trusted service adapters."""
        return OwnerTokenCodec(
            secret=self.token_secret,
            issuer=self.token_issuer,
            audience=self.token_audience,
        )


def create_runtime_app(config: RuntimeConfig) -> FastAPI:
    """Compose the durable repository, application service, and HTTP adapter."""
    config.database.parent.mkdir(parents=True, exist_ok=True)
    repository = SqliteHabitRepository(config.database)
    app = create_app(
        service=HabitService(repository),
        tokens=config.token_codec(),
        readiness=repository.is_ready,
    )
    app.router.add_event_handler("shutdown", repository.close)
    return app


def create_app_from_environment() -> FastAPI:
    """ASGI factory for Uvicorn and other compatible process managers."""
    return create_runtime_app(RuntimeConfig.from_environment(os.environ))


def main() -> None:
    """Run the deployable ASGI service using its environment configuration."""
    uvicorn.run("habit_goblin.main:create_app_from_environment", factory=True)


if __name__ == "__main__":
    main()
