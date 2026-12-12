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
    return (
        TestClient(create_app(service=service, tokens=codec, clock=lambda: NOW)),
        codec,
    )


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


def test_http_create_retries_and_list_are_owner_scoped() -> None:
    client, codec = _client()
    owner_headers = _authorization(codec, "owner-a") | {
        "Idempotency-Key": "offline-create-1",
    }
    first = client.post("/v1/habits", headers=owner_headers, json=_habit_payload())
    replayed = client.post("/v1/habits", headers=owner_headers, json=_habit_payload())
    listed = client.get("/v1/habits", headers=_authorization(codec, "owner-a"))
    other = client.get("/v1/habits", headers=_authorization(codec, "owner-b"))

    assert first.status_code == 201
    assert replayed.status_code == 201
    assert replayed.json()["id"] == first.json()["id"]
    assert listed.json() == [first.json()]
    assert other.json() == []

    changed = _habit_payload()
    changed["name"] = "Changed payload"
    conflict = client.post("/v1/habits", headers=owner_headers, json=changed)
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "habit_idempotency_conflict"}


def test_http_owner_erasure_removes_only_authenticated_owner_data() -> None:
    client, codec = _client()
    owner_a = _authorization(codec, "owner-a") | {
        "Idempotency-Key": "owner-a-create",
    }
    owner_b = _authorization(codec, "owner-b")
    erased = client.post("/v1/habits", headers=owner_a, json=_habit_payload()).json()
    preserved = client.post("/v1/habits", headers=owner_b, json=_habit_payload()).json()

    response = client.delete("/v1/account", headers=_authorization(codec, "owner-a"))

    assert response.status_code == 200
    assert response.json() == {"rows_erased": 3}
    assert client.get("/v1/habits", headers=owner_a).json() == []
    assert client.get("/v1/habits", headers=owner_b).json() == [preserved]
    assert client.delete("/v1/account", headers=owner_a).json() == {"rows_erased": 0}
    assert erased["id"] != preserved["id"]


def test_http_export_returns_complete_authoritative_owner_graph() -> None:
    """Export every retained domain record without crossing owner boundaries."""
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    other_headers = _authorization(codec, "owner-b")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    other = client.post(
        "/v1/habits",
        headers=other_headers,
        json=_habit_payload(),
    ).json()
    habit_id = habit["id"]
    client.post(
        f"/v1/habits/{habit_id}/transitions/pause",
        headers=headers,
        json={"occurred_at": "2026-12-09T20:01:00Z"},
    )
    event = client.post(
        f"/v1/habits/{habit_id}/events",
        headers=headers | {"Idempotency-Key": "export-event"},
        json={
            "kind": "completion",
            "occurred_at": "2026-12-09T20:02:00Z",
            "note": "portable private note",
        },
    ).json()
    review = client.post(
        f"/v1/habits/{habit_id}/reviews",
        headers=headers | {"Idempotency-Key": "export-review"},
        json={
            "energy_answer": "steady",
            "friction_answer": "manageable",
            "decision": "keep",
            "reviewed_at": "2026-12-09T20:03:00Z",
            "reflection": "portable private reflection",
        },
    ).json()
    reminder = client.post(
        f"/v1/habits/{habit_id}/reminders",
        headers=headers | {"Idempotency-Key": "export-reminder"},
        json={"local_time": "07:30:00", "timezone": "America/Los_Angeles"},
    ).json()

    response = client.get("/v1/export", headers=headers)

    assert response.status_code == 200
    document = response.json()
    assert document["format"] == "habit-goblin-export"
    assert document["format_version"] == 1
    assert len(document["habits"]) == 1
    record = document["habits"][0]
    assert record["habit"]["id"] == habit_id
    assert record["habit"]["owner_id"] == "owner-a"
    assert len(record["cadence_history"]) == 1
    assert record["lifecycle_history"][0]["transition"] == "pause"
    assert record["events"] == [event]
    assert record["reviews"] == [review]
    assert record["reminders"] == [reminder]
    assert other["id"] not in response.text


def test_http_export_requires_authenticated_owner() -> None:
    """Never accept caller-selected identity for a portable archive."""
    client, _codec = _client()

    response = client.get("/v1/export")

    assert response.status_code == 401
    assert response.json() == {"detail": "owner_token_required"}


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


def test_http_review_lifecycle_is_idempotent_owner_scoped_and_purgeable() -> None:
    """Expose review history without allowing a retry to restore purged prose."""
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    other_headers = _authorization(codec, "owner-b")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    review_url = f"/v1/habits/{habit['id']}/reviews"
    review_headers = headers | {"Idempotency-Key": "keep-review"}
    payload = {
        "energy_answer": "steady",
        "friction_answer": "calendar helped",
        "decision": "keep",
        "reviewed_at": "2026-12-09T12:00:00-08:00",
        "reflection": "Private review words",
    }

    created = client.post(review_url, headers=review_headers, json=payload)
    review_id = created.json()["id"]
    fetched = client.get(f"{review_url}/{review_id}", headers=headers)
    listed = client.get(review_url, headers=headers)
    forbidden = client.get(review_url, headers=other_headers)
    cleared = client.delete(
        f"{review_url}/{review_id}/reflection",
        headers=headers,
    )
    replayed = client.post(review_url, headers=review_headers, json=payload)

    assert created.status_code == 201
    assert created.json()["owner_id"] == "owner-a"
    assert created.json()["reviewed_at"] == "2026-12-09T20:00:00Z"
    assert fetched.json() == created.json()
    assert listed.json() == [created.json()]
    assert forbidden.status_code == 403
    assert forbidden.json() == {"detail": "habit_forbidden"}
    assert cleared.status_code == 200
    assert cleared.json()["reflection"] is None
    assert replayed.status_code == 201
    assert replayed.json()["id"] == review_id
    assert replayed.json()["reflection"] is None
    assert replayed.json()["replayed"] is True


def test_http_review_errors_are_stable_and_do_not_echo_reflection() -> None:
    """Keep sensitive review prose out of transport and domain error responses."""
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    review_url = f"/v1/habits/{habit['id']}/reviews"
    private_words = "never echo this private review"
    payload = {
        "energy_answer": "steady",
        "friction_answer": "manageable",
        "decision": "keep",
        "reviewed_at": "2026-12-09T20:00:00",
        "reflection": private_words,
    }

    missing_key = client.post(review_url, headers=headers, json=payload)
    invalid = client.post(
        review_url,
        headers=headers | {"Idempotency-Key": "invalid-review-time"},
        json=payload,
    )
    missing = client.get(f"{review_url}/missing", headers=headers)

    assert missing_key.status_code == 422
    assert missing_key.json() == {"detail": "review_idempotency_key_required"}
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "review_timestamp_invalid"}
    assert private_words not in invalid.text
    assert missing.status_code == 404
    assert missing.json() == {"detail": "review_not_found"}


def test_http_review_uses_trusted_current_date_for_cadence_revision() -> None:
    """Reject a revision backdated through the caller-authored review timestamp."""
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    response = client.post(
        f"/v1/habits/{habit['id']}/reviews",
        headers=headers | {"Idempotency-Key": "backdated-revision"},
        json={
            "energy_answer": "steady",
            "friction_answer": "calendar helped",
            "decision": "revise",
            "reviewed_at": "2026-12-01T20:00:00Z",
            "revision": {
                "cadence": {
                    "target": 20,
                    "target_unit": "minutes",
                    "frequency_unit": "per_day",
                    "days_of_week": [],
                },
                "cadence_effective_on": "2026-12-05",
            },
        },
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "cadence_revision_not_future"}


def test_http_reminder_lifecycle_is_idempotent_owner_scoped_and_due() -> None:
    """Expose durable reminder CRUD and owner-scoped dispatch evaluation."""
    now = datetime(2026, 12, 11, 15, 30, tzinfo=UTC)
    codec = OwnerTokenCodec(secret=b"test-only-owner-token-key", now=lambda: NOW)
    service = HabitService(InMemoryHabitRepository(), clock=lambda: now)
    client = TestClient(create_app(service=service, tokens=codec))
    headers = _authorization(codec, "owner-a")
    other_headers = _authorization(codec, "owner-b")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    reminder_url = f"/v1/habits/{habit['id']}/reminders"
    create_headers = headers | {"Idempotency-Key": "morning-reminder"}
    payload = {"local_time": "07:30:00", "timezone": "America/Los_Angeles"}

    created = client.post(reminder_url, headers=create_headers, json=payload)
    replayed = client.post(reminder_url, headers=create_headers, json=payload)
    reminder_id = created.json()["id"]
    listed = client.get(reminder_url, headers=headers)
    forbidden = client.get(reminder_url, headers=other_headers)
    due = client.get("/v1/reminders/due", headers=headers)
    updated = client.patch(
        f"{reminder_url}/{reminder_id}",
        headers=headers | {"Idempotency-Key": "move-reminder"},
        json={"expected_version": 0, "local_time": "08:00:00"},
    )
    deleted = client.request(
        "DELETE",
        f"{reminder_url}/{reminder_id}",
        headers=headers | {"Idempotency-Key": "delete-reminder"},
        json={"expected_version": 1},
    )
    delete_replay = client.request(
        "DELETE",
        f"{reminder_url}/{reminder_id}",
        headers=headers | {"Idempotency-Key": "delete-reminder"},
        json={"expected_version": 1},
    )

    assert created.status_code == 201
    assert created.json()["local_time"] == "07:30:00"
    assert replayed.status_code == 201
    assert replayed.json()["id"] == reminder_id
    assert replayed.json()["replayed"] is True
    assert listed.json() == [created.json()]
    assert forbidden.status_code == 403
    assert forbidden.json() == {"detail": "habit_forbidden"}
    assert due.json()["evaluated_at"] == "2026-12-11T15:30:00Z"
    assert due.json()["dispatches"][0]["reminder"]["id"] == reminder_id
    assert due.json()["dispatches"][0]["scheduled_for"] == ("2026-12-11T15:30:00Z")
    assert updated.json()["local_time"] == "08:00:00"
    assert updated.json()["timezone"] == "America/Los_Angeles"
    assert deleted.json() == {
        "reminder_id": reminder_id,
        "deleted": True,
        "replayed": False,
    }
    assert delete_replay.json() == {
        "reminder_id": reminder_id,
        "deleted": True,
        "replayed": True,
    }


def test_http_reminder_errors_are_stable() -> None:
    """Reject missing retry keys and host-dependent schedule input."""
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    reminder_url = f"/v1/habits/{habit['id']}/reminders"
    payload = {"local_time": "07:30:00", "timezone": "America/Los_Angeles"}

    missing_key = client.post(reminder_url, headers=headers, json=payload)
    invalid_zone = client.post(
        reminder_url,
        headers=headers | {"Idempotency-Key": "invalid-zone"},
        json={"local_time": "07:30:00", "timezone": "localtime"},
    )

    assert missing_key.status_code == 422
    assert missing_key.json() == {"detail": "reminder_idempotency_key_required"}
    assert invalid_zone.status_code == 422
    assert invalid_zone.json() == {"detail": "timezone_invalid"}


def test_incomplete_review_does_not_echo_submitted_text() -> None:
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    response = client.post(
        f"/v1/habits/{habit['id']}/reviews",
        headers=headers | {"Idempotency-Key": "incomplete"},
        json={"reflection": "private synthetic prose"},
    )
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_request"}


def test_backdated_transitions_leave_reminders_and_reviews_consistent() -> None:
    client, codec = _client()
    headers = _authorization(codec, "owner-a")
    habit = client.post("/v1/habits", headers=headers, json=_habit_payload()).json()
    path = f"/v1/habits/{habit['id']}"
    time = {"occurred_at": "2026-12-11T12:00:00+00:00"}
    assert (
        client.post(path + "/transitions/pause", headers=headers, json=time).status_code
        == 200
    )
    earlier = "2026-12-11T03:00:00-08:00"
    rejected = client.post(
        path + "/transitions/resume", headers=headers, json={"occurred_at": earlier}
    )
    assert rejected.status_code == 409
    assert rejected.json() == {"detail": "lifecycle_out_of_order"}
    rejected_review = client.post(
        path + "/reviews",
        headers=headers | {"Idempotency-Key": "earlier"},
        json={
            "decision": "release",
            "energy_answer": "low",
            "friction_answer": "rain",
            "reviewed_at": earlier,
        },
    )
    assert rejected_review.status_code == 409
    assert client.get(path + "/reviews", headers=headers).json() == []
    assert client.get(path, headers=headers).json()["state"] == "paused"
    assert len(client.get(path + "/lifecycle-history", headers=headers).json()) == 1
    assert (
        client.post(
            path + "/transitions/resume", headers=headers, json=time
        ).status_code
        == 200
    )


def test_interactive_api_docs_use_a_bearer_security_scheme() -> None:
    client, _codec = _client()
    schema = client.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["OwnerToken"]["scheme"] == "bearer"
    assert schema["paths"]["/v1/habits"]["get"]["security"] == [{"OwnerToken": []}]
    assert "security" not in schema["paths"]["/health"]["get"]
