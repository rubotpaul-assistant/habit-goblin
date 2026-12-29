"""The HTTP client: what is sent, what is read, and what an error gives away."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import httpx2
import pytest

from habit_goblin.adepthood import (
    AdepthoodClient,
    AdepthoodRefusalError,
    AdepthoodUnavailableError,
    open_http,
)
from tests.fake_adepthood import NOTE, ORIGIN, FakeAdepthood

if TYPE_CHECKING:
    from collections.abc import Callable

    from habit_goblin.adepthood import Receipt

    Handler = Callable[[httpx2.Request], httpx2.Response]

HABIT_NAME = "Morning sit"
AT = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)


def _client(handler: Handler) -> AdepthoodClient:
    return AdepthoodClient(open_http(ORIGIN, NOTE, httpx2.MockTransport(handler)))


def _always(status: int = 200, **response: Any) -> Handler:
    return lambda _request: httpx2.Response(status, **response)


def _complete(client: AdepthoodClient, units: float | None = 10.0) -> Receipt:
    return client.record(12, AT, units, "sit-2026-12-19")


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(f"no route for {HABIT_NAME}", request=request)


def _slow(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ReadTimeout("timed out", request=request)


def test_each_question_carries_the_note_and_its_dates() -> None:
    adepthood = FakeAdepthood()
    asked: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        target = request.url.raw_path.decode()
        status, body = adepthood.handle("GET", target, dict(request.headers), b"")
        return httpx2.Response(status, json=body)

    client = _client(handler)
    assert client.access().timezone.key == "America/Los_Angeles"
    assert client.today().local_date == date(2026, 12, 19)
    client.today(date(2026, 12, 1))
    client.days(date(2026, 12, 1), date(2026, 12, 19))
    client.days(date(2026, 12, 1), date(2026, 12, 19), 12)

    assert [str(request.url) for request in asked] == [
        f"{ORIGIN}/agents/habits/access",
        f"{ORIGIN}/agents/habits/today",
        f"{ORIGIN}/agents/habits/today?on=2026-12-01",
        f"{ORIGIN}/agents/habits/days?from=2026-12-01&to=2026-12-19",
        f"{ORIGIN}/agents/habits/days?from=2026-12-01&to=2026-12-19&habit_id=12",
    ]
    assert {request.headers["Authorization"] for request in asked} == {f"Bearer {NOTE}"}


@pytest.mark.parametrize(
    ("units", "amount"), [(None, {}), (2.5, {"completed_units": 2.5})]
)
def test_a_record_is_the_moment_and_the_amount_under_its_key(
    units: float | None, amount: dict[str, float]
) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, HABIT_NAME)

    receipt = _complete(adepthood.client(), units)

    ((path, headers, body),) = adepthood.posts
    assert path == "/agents/habits/12/completions"
    assert headers["idempotency-key"] == "sit-2026-12-19"
    assert body == {"occurred_at": "2026-12-20T03:00:00+00:00"} | amount
    assert receipt.local_day == date(2026, 12, 19)


@pytest.mark.parametrize(
    ("status", "detail", "code"),
    [
        (400, "completion_date_in_future", "completion_date_in_future"),
        (400, "completion_date_too_old", "completion_date_too_old"),
        (400, "amount_required", "amount_required"),
        (403, "not_allowed", "not_allowed"),
        (404, "habit_not_found", "habit_not_found"),
        (404, "Not Found", "not_found"),
        (403, "Forbidden", "forbidden"),
        (429, "Rate limit exceeded: 5/minute", "rate_limited"),
        (422, [{"msg": HABIT_NAME}], "adepthood_rejected"),
        (400, HABIT_NAME, "adepthood_rejected"),
        (400, "x" * 65, "adepthood_rejected"),
        (400, "trailing_newline\n", "adepthood_rejected"),
    ],
)
def test_a_refusal_is_adepthoods_code_or_one_named_by_its_status(
    status: int, detail: object, code: str
) -> None:
    with pytest.raises(AdepthoodRefusalError) as refusal:
        _complete(_client(_always(status, json={"detail": detail})))

    assert refusal.value.code == str(refusal.value) == code


OUTAGES = [
    _unreachable,
    _slow,
    _always(500, text=HABIT_NAME),
    _always(503, json={"detail": "not_linked"}),
    _always(401, json={"detail": "unauthorized"}),
    _always(403, text="<html>Forbidden</html>"),
    # What a host answers while no deployment is running.
    _always(404, json={"status": "error", "message": "Application not found"}),
    _always(302, headers={"Location": "https://elsewhere.example/"}),
    _always(204),
    _always(text=f"<html>{HABIT_NAME}</html>"),
    _always(content=b"\xff\xfe"),
    _always(json=[HABIT_NAME]),
    _always(json={"timezone": "Mars/Olympus", "scopes": []}),
]


@pytest.mark.parametrize("handler", OUTAGES)
def test_an_outage_is_unavailable_and_gives_nothing_away(handler: Handler) -> None:
    for ask in (AdepthoodClient.access, AdepthoodClient.today, _complete):
        with pytest.raises(AdepthoodUnavailableError) as outage:
            ask(_client(handler))

        error = outage.value
        assert str(error).startswith("adepthood_unavailable: ")
        assert error.__cause__ is None
        assert error.__context__ is None
        assert NOTE not in str(error)
        assert HABIT_NAME not in str(error)


def test_a_redirect_is_not_followed_with_the_note() -> None:
    asked: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.host)
        return httpx2.Response(307, headers={"Location": "https://elsewhere.example/"})

    with pytest.raises(AdepthoodUnavailableError):
        _client(handler).today()

    assert asked == ["adepthood.example"]


def test_a_call_stops_asking_before_the_gateway_stops_waiting() -> None:
    """Each wait is short, and shorter still as the time for the call runs out."""
    waits: list[dict[str, float]] = []
    ticks = iter([0.0, 0.0, 1.0, 14.0, 15.0])

    def handler(request: httpx2.Request) -> httpx2.Response:
        waits.append(request.extensions["timeout"])
        return httpx2.Response(500)

    http = open_http(ORIGIN, NOTE, httpx2.MockTransport(handler))
    client = AdepthoodClient(http, lambda: next(ticks))
    for ask in (client.access, client.today, client.today, client.today):
        with pytest.raises(AdepthoodUnavailableError):
            ask()

    assert [(wait["connect"], wait["read"]) for wait in waits] == [
        (3.0, 3.0),
        (3.0, 5.0),
        (1.0, 1.0),
    ]


def test_nothing_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    adepthood = FakeAdepthood()
    adepthood.add(12, HABIT_NAME)

    with caplog.at_level(logging.INFO):
        client = adepthood.client()
        client.today()
        _complete(client)

    assert caplog.text == ""


def test_proxy_and_netrc_settings_are_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")

    with open_http(ORIGIN, NOTE) as http:
        assert http.trust_env is False
        assert http.follow_redirects is False
