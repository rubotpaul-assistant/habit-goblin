"""Runtime composition tests for the deployable ASGI application."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from habit_goblin.main import RuntimeConfig, create_runtime_app


def test_runtime_config_requires_database_and_signing_key(tmp_path: Path) -> None:
    """Fail closed when required runtime-owned resources are missing."""
    with pytest.raises(ValueError, match="HABIT_GOBLIN_DATABASE"):
        RuntimeConfig.from_environment({})

    with pytest.raises(ValueError, match="HABIT_GOBLIN_TOKEN_SECRET"):
        RuntimeConfig.from_environment({"HABIT_GOBLIN_DATABASE": str(tmp_path / "db")})


def test_runtime_app_reports_readiness_and_persists_across_restart(
    tmp_path: Path,
) -> None:
    """Compose durable storage and recover an HTTP-created Habit after restart."""
    config = RuntimeConfig(
        database=tmp_path / "habit-goblin.sqlite3",
        token_secret=b"test-only-runtime-signing-key",
        token_issuer="adepthood",
        token_audience="habit-goblin",
    )
    headers: dict[str, str]
    habit_id: str

    with TestClient(create_runtime_app(config)) as first:
        codec = config.token_codec()
        headers = {"Authorization": f"Bearer {codec.issue(owner_id='owner-a')}"}
        assert first.get("/health/ready").json() == {"status": "ready"}
        response = first.post(
            "/v1/habits",
            headers=headers,
            json={
                "name": "Morning walk",
                "start_date": "2026-12-09",
                "cadence": {
                    "target": 15,
                    "target_unit": "minutes",
                    "frequency_unit": "per_day",
                },
            },
        )
        assert response.status_code == 201
        habit_id = response.json()["id"]

    with TestClient(create_runtime_app(config)) as restarted:
        response = restarted.get(f"/v1/habits/{habit_id}", headers=headers)

    assert response.status_code == 200
    assert response.json()["name"] == "Morning walk"
