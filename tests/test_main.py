"""Runtime composition tests for the deployable ASGI application."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from habit_goblin.main import RuntimeConfig, create_runtime_app


def test_runtime_config_requires_database_and_signing_key(tmp_path: Path) -> None:
    """Fail closed when required runtime-owned resources are missing."""
    with pytest.raises(ValueError, match="HABIT_GOBLIN_DATABASE"):
        RuntimeConfig.from_environment({}, credential_reader=lambda *_: None)

    with pytest.raises(ValueError, match="OS keyring"):
        RuntimeConfig.from_environment(
            {"HABIT_GOBLIN_DATABASE": str(tmp_path / "db")},
            credential_reader=lambda *_: None,
        )


def test_runtime_config_reads_signing_key_from_os_keyring(tmp_path: Path) -> None:
    """Keep the owner-token signing credential out of process environment."""
    requested_credentials: list[tuple[str, str]] = []

    def read_credential(service: str, username: str) -> str:
        requested_credentials.append((service, username))
        return "test-only-runtime-signing-key"

    config = RuntimeConfig.from_environment(
        {
            "HABIT_GOBLIN_DATABASE": str(tmp_path / "db"),
            "HABIT_GOBLIN_TOKEN_ISSUER": "adepthood",
        },
        credential_reader=read_credential,
    )

    assert requested_credentials == [("habit-goblin", "owner-token-signing-key")]
    assert config.token_secret == b"test-only-runtime-signing-key"
    assert config.token_issuer == "adepthood"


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
    event_id: str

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
        event = first.post(
            f"/v1/habits/{habit_id}/events",
            headers=headers | {"Idempotency-Key": "runtime-event"},
            json={
                "kind": "completion",
                "occurred_at": "2026-12-09T08:00:00-08:00",
                "quantity": 15,
                "unit": "minutes",
            },
        )
        assert event.status_code == 201
        event_id = event.json()["id"]

    with TestClient(create_runtime_app(config)) as restarted:
        response = restarted.get(f"/v1/habits/{habit_id}", headers=headers)
        events = restarted.get(f"/v1/habits/{habit_id}/events", headers=headers)

    assert response.status_code == 200
    assert response.json()["name"] == "Morning walk"
    assert events.status_code == 200
    assert [event["id"] for event in events.json()] == [event_id]
