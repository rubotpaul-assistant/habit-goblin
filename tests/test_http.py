"""HTTP contract tests over the shared Habit application service."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from habit_goblin.auth import OwnerTokenCodec
from habit_goblin.http import create_app
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService

NOW = datetime(2026, 12, 9, 20, tzinfo=UTC)


def _client() -> tuple[TestClient, OwnerTokenCodec]:
    codec = OwnerTokenCodec(secret=b"test-only-owner-token-key", now=lambda: NOW)
    service = HabitService(InMemoryHabitRepository())
    return TestClient(create_app(service=service, tokens=codec)), codec


def _authorization(codec: OwnerTokenCodec, owner_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {codec.issue(owner_id=owner_id)}"}


def _habit_payload() -> dict[str, object]:
    return {
        "name": "Morning walk",
        "start_date": "2026-12-09",
        "smallest_completion_unit": 1,
        "cadence": {
            "target": 15,
            "target_unit": "minutes",
            "frequency_unit": "per_day",
            "days_of_week": [],
        },
    }


def test_http_requires_authenticated_owner() -> None:
    client, _codec = _client()
    response = client.post("/v1/habits", json={})
    assert response.status_code == 401
    assert response.json() == {"detail": "owner_token_required"}


def test_readiness_reports_unavailable_storage() -> None:
    """Return a non-success status when the owned persistence layer is unavailable."""
    codec = OwnerTokenCodec(secret=b"test-only-owner-token-key", now=lambda: NOW)
    service = HabitService(InMemoryHabitRepository())
    client = TestClient(create_app(service=service, tokens=codec, readiness=bool))

    payload = (response := client.get("/health/ready")).json()

    assert response.status_code == 503
    assert payload == {"status": "not_ready"}


def test_create_get_and_transition_use_token_owner() -> None:
    client, codec = _client()
    headers = _authorization(codec, "adepthood:user:42")
    created = client.post("/v1/habits", headers=headers, json=_habit_payload())
    habit_id = created.json()["id"]
    fetched = client.get(f"/v1/habits/{habit_id}", headers=headers)
    paused = client.post(
        f"/v1/habits/{habit_id}/transitions/pause",
        headers=headers,
        json={"occurred_at": "2026-12-09T20:00:00Z"},
    )
    assert created.status_code == 201
    assert fetched.json()["owner_id"] == "adepthood:user:42"
    assert paused.json()["changed"] is True
    assert paused.json()["habit"]["state"] == "paused"


def test_http_rejects_cross_owner_access() -> None:
    client, codec = _client()
    created = client.post(
        "/v1/habits",
        headers=_authorization(codec, "owner-a"),
        json=_habit_payload(),
    )
    response = client.get(
        f"/v1/habits/{created.json()['id']}",
        headers=_authorization(codec, "owner-b"),
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "habit_forbidden"}


def test_expired_owner_token_is_rejected() -> None:
    client, codec = _client()
    expired = codec.issue(owner_id="owner-a", expires_at=NOW - timedelta(seconds=1))
    response = client.get(
        "/v1/habits/missing",
        headers={"Authorization": f"Bearer {expired}"},
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "owner_token_invalid"}


def test_patch_distinguishes_omitted_fields_from_explicit_null() -> None:
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    payload = _habit_payload()
    payload["intention"] = "Get outside before work"
    created = client.post("/v1/habits", headers=headers, json=payload)
    habit_id = created.json()["id"]

    preserved = client.patch(
        f"/v1/habits/{habit_id}",
        headers=headers,
        json={"review_date": "2026-12-31"},
    )
    cleared = client.patch(
        f"/v1/habits/{habit_id}",
        headers=headers,
        json={"intention": None},
    )

    assert preserved.status_code == 200
    assert preserved.json()["name"] == "Morning walk"
    assert preserved.json()["intention"] == "Get outside before work"
    assert preserved.json()["review_date"] == "2026-12-31"
    assert cleared.status_code == 200
    assert cleared.json()["intention"] is None


def test_http_event_lifecycle_is_idempotent_and_owner_scoped() -> None:
    """Expose create, correction, listing, and deletion over the shared service."""
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    create_headers = headers | {"Idempotency-Key": "create-observation"}
    payload = {
        "kind": "partial",
        "occurred_at": "2026-12-09T08:00:00-08:00",
        "quantity": 10,
        "unit": "minutes",
        "note": "Private context",
    }

    created = client.post(
        f"/v1/habits/{habit['id']}/events",
        headers=create_headers,
        json=payload,
    )
    replayed = client.post(
        f"/v1/habits/{habit['id']}/events",
        headers=create_headers,
        json=payload,
    )
    event_id = created.json()["id"]
    corrected = client.patch(
        f"/v1/habits/{habit['id']}/events/{event_id}",
        headers=headers | {"Idempotency-Key": "clear-note"},
        json={"expected_version": 0, "note": None},
    )
    listed = client.get(f"/v1/habits/{habit['id']}/events", headers=headers)
    forbidden = client.get(
        f"/v1/habits/{habit['id']}/events",
        headers=_authorization(codec, "owner-b"),
    )
    deleted = client.request(
        "DELETE",
        f"/v1/habits/{habit['id']}/events/{event_id}",
        headers=headers | {"Idempotency-Key": "delete-observation"},
        json={"expected_version": 1},
    )
    delete_replay = client.request(
        "DELETE",
        f"/v1/habits/{habit['id']}/events/{event_id}",
        headers=headers | {"Idempotency-Key": "delete-observation"},
        json={"expected_version": 1},
    )

    assert created.status_code == 201
    assert created.json()["occurred_at"] == "2026-12-09T16:00:00Z"
    assert replayed.status_code == 201
    assert replayed.json()["id"] == event_id
    assert replayed.json()["replayed"] is True
    assert corrected.status_code == 200
    assert corrected.json()["note"] is None
    assert listed.json() == [corrected.json()]
    assert forbidden.status_code == 403
    assert deleted.json() == {"event_id": event_id, "deleted": True, "replayed": False}
    assert delete_replay.json() == {
        "event_id": event_id,
        "deleted": True,
        "replayed": True,
    }


def test_http_event_errors_are_stable_and_do_not_echo_sensitive_notes() -> None:
    """Reject unsafe event input without reflecting a valid note in domain errors."""
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    event_url = f"/v1/habits/{habit['id']}/events"

    missing_key = client.post(
        event_url,
        headers=headers,
        json={"kind": "completion", "occurred_at": "2026-12-09T20:00:00Z"},
    )
    invalid = client.post(
        event_url,
        headers=headers | {"Idempotency-Key": "invalid-time"},
        json={
            "kind": "completion",
            "occurred_at": "2026-12-09T20:00:00",
            "note": "never echo this private note",
        },
    )

    assert missing_key.status_code == 422
    assert missing_key.json() == {"detail": "event_idempotency_key_required"}
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "event_timestamp_invalid"}
    assert "never echo this private note" not in invalid.text


def test_http_today_uses_authenticated_owner_and_strict_query_contract() -> None:
    """Expose deterministic owner-scoped due decisions without host calendar use."""
    codec = OwnerTokenCodec(secret=b"test-only-owner-token-key", now=lambda: NOW)
    service = HabitService(InMemoryHabitRepository(), clock=lambda: NOW)
    client = TestClient(create_app(service=service, tokens=codec))
    owner_headers = _authorization(codec, "owner-a")
    other_headers = _authorization(codec, "owner-b")
    client.post("/v1/habits", headers=owner_headers, json=_habit_payload())
    client.post("/v1/habits", headers=other_headers, json=_habit_payload())

    response = client.get(
        "/v1/habits/today",
        headers=owner_headers,
        params={"timezone": "America/Los_Angeles"},
    )
    invalid_zone = client.get(
        "/v1/habits/today",
        headers=owner_headers,
        params={"timezone": "UTC+02:00"},
    )
    unknown_field = client.get(
        "/v1/habits/today",
        headers=owner_headers,
        params={"timezone": "UTC", "owner_id": "owner-b"},
    )

    assert response.status_code == 200
    assert response.json()["local_date"] == "2026-12-09"
    assert len(response.json()["habits"]) == 1
    assert response.json()["habits"][0]["habit"]["owner_id"] == "owner-a"
    assert response.json()["habits"][0]["rule"] == "daily_cadence"
    assert invalid_zone.status_code == 422
    assert invalid_zone.json() == {"detail": "timezone_invalid"}
    assert unknown_field.status_code == 422
