"""Adepthood-mode tools: each call is one request to Adepthood, nothing is stored."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult

from habit_goblin.adepthood import (
    AdepthoodError,
    AdepthoodHabitsClient,
    register_adepthood_tools,
)
from habit_goblin.mcp import HabitMCPServer

if TYPE_CHECKING:
    from collections.abc import Callable

    from mcp.server.mcpserver import MCPServer

ORIGIN = "https://adepthood.example"
TOKEN = "header.payload.signature"
HABIT_NAME = "Morning sit"
TODAY = {
    "timezone": "America/Los_Angeles",
    "local_date": "2026-12-18",
    "habits": [
        {
            "habit_id": 12,
            "name": HABIT_NAME,
            "stage": "beige",
            "is_carryover": False,
            "streak": 3,
            "day_units": 0.0,
            "goals": [
                {
                    "goal_id": 31,
                    "tier": "low",
                    "target": 5.0,
                    "target_unit": "minutes",
                    "frequency": 1.0,
                    "frequency_unit": "per_day",
                    "is_additive": True,
                }
            ],
        }
    ],
}
RECEIPT = {
    "habit_id": 12,
    "goal_id": 31,
    "local_day": "2026-12-17",
    "streak": 4,
    "day_units": 10.0,
    "reason_code": "streak_incremented",
    "milestones": [],
}
EVENT = {
    "habit_id": 12,
    "kind": "completion",
    "occurred_at": "2026-12-17T23:58:00-08:00",
    "idempotency_key": "sit-2026-12-17",
}


class Adepthood:
    """Answer every request the same way and keep what was asked."""

    def __init__(self, status: int = 200, **response: Any) -> None:
        self.requests: list[httpx2.Request] = []
        self._status = status
        self._response = response or {"json": RECEIPT}

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(self._status, **self._response)

    @property
    def sent(self) -> Any:
        """Return the JSON body of the only request that was made."""
        (request,) = self.requests
        return json.loads(request.content)


def _client(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> AdepthoodHabitsClient:
    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    return AdepthoodHabitsClient(ORIGIN, TOKEN, http)


def _server(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> MCPServer[None]:
    server: MCPServer[None] = HabitMCPServer(name="test", version="0")
    return register_adepthood_tools(server, _client(handler))


def _call(server: MCPServer[None], tool: str, arguments: dict[str, Any]) -> Any:
    result = asyncio.run(server.call_tool(tool, arguments))
    assert isinstance(result, CallToolResult)
    assert not result.is_error
    return result.structured_content


def _record(adepthood: Adepthood, **changes: Any) -> Any:
    return _call(_server(adepthood), "habit_event_record", EVENT | changes)


def _complete(client: AdepthoodHabitsClient, units: float | None = 10.0) -> Any:
    return client.record_completion(
        habit_id=12,
        completed_on=date(2026, 12, 17),
        did_complete=True,
        completed_units=units,
        idempotency_key="sit-2026-12-17",
    )


def test_today_asks_adepthood_as_the_token_holder_and_returns_its_answer() -> None:
    adepthood = Adepthood(json=TODAY)

    answer = _client(adepthood).today()

    (request,) = adepthood.requests
    assert request.method == "GET"
    assert str(request.url) == "https://adepthood.example/agents/habits/today"
    assert request.headers["Authorization"] == "Bearer header.payload.signature"
    assert "Idempotency-Key" not in request.headers
    assert request.content == b""
    assert answer == TODAY


def test_record_completion_posts_the_day_under_the_idempotency_key() -> None:
    adepthood = Adepthood()

    answer = _complete(_client(adepthood))

    (request,) = adepthood.requests
    assert request.method == "POST"
    assert str(request.url) == (
        "https://adepthood.example/agents/habits/12/completions"
    )
    assert request.headers["Authorization"] == "Bearer header.payload.signature"
    assert request.headers["Idempotency-Key"] == "sit-2026-12-17"
    assert request.headers["Content-Type"] == "application/json"
    assert adepthood.sent == {
        "completed_on": "2026-12-17",
        "did_complete": True,
        "completed_units": 10.0,
    }
    assert answer == RECEIPT


def test_record_completion_leaves_out_units_that_were_not_given() -> None:
    adepthood = Adepthood()

    _complete(_client(adepthood), units=None)

    assert adepthood.sent == {"completed_on": "2026-12-17", "did_complete": True}


@pytest.mark.parametrize(
    ("status", "response", "code"),
    [
        (400, {"json": {"detail": "completion_date_in_future"}}, None),
        (400, {"json": {"detail": "completion_date_too_old"}}, None),
        (403, {"json": {"detail": "insufficient_scope"}}, None),
        (404, {"json": {"detail": "habit_not_found"}}, None),
        (409, {"json": {"detail": "idempotency_key_reused"}}, None),
        (503, {"json": {"detail": "maintenance"}}, None),
        (401, {"content": b""}, "unauthorized"),
        (401, {"json": {"detail": "Could not validate credentials"}}, "unauthorized"),
        (403, {"text": "<html>Forbidden</html>"}, "forbidden"),
        (404, {"json": {"detail": "Not Found"}}, "not_found"),
        (429, {"json": {"detail": "Rate limit exceeded: 5/minute"}}, "rate_limited"),
        (422, {"json": {"detail": [{"msg": HABIT_NAME}]}}, "adepthood_rejected"),
        (400, {"json": {"detail": HABIT_NAME}}, "adepthood_rejected"),
        (400, {"json": {"detail": "x" * 65}}, "adepthood_rejected"),
        (400, {"json": {"detail": "trailing_newline\n"}}, "adepthood_rejected"),
        (400, {"json": [HABIT_NAME]}, "adepthood_rejected"),
        (500, {"text": HABIT_NAME}, "adepthood_rejected"),
    ],
)
def test_a_refusal_carries_adepthoods_code_or_one_named_by_its_status(
    status: int, response: dict[str, Any], code: str | None
) -> None:
    adepthood = Adepthood(status, **response)

    with pytest.raises(AdepthoodError) as refusal:
        _complete(_client(adepthood))

    assert refusal.value.code == (code or response["json"]["detail"])
    assert len(adepthood.requests) == 1


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(f"no route for {HABIT_NAME}", request=request)


def _slow(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ReadTimeout("timed out", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _unreachable,
        _slow,
        Adepthood(text=f"<html>{HABIT_NAME}</html>"),
        Adepthood(content=b"\xff\xfe"),
        Adepthood(json=[TODAY]),
        Adepthood(json=HABIT_NAME),
        Adepthood(204, content=b""),
        Adepthood(302, headers={"Location": "https://elsewhere.example/"}),
    ],
)
def test_an_outage_or_an_unreadable_answer_is_unavailable(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> None:
    with pytest.raises(AdepthoodError) as outage:
        _client(handler).today()

    assert outage.value.code == "adepthood_unavailable"


def test_a_redirect_is_not_followed_with_the_token() -> None:
    adepthood = Adepthood(307, headers={"Location": "https://elsewhere.example/"})
    http = httpx2.Client(
        transport=httpx2.MockTransport(adepthood), follow_redirects=False
    )

    with pytest.raises(AdepthoodError):
        AdepthoodHabitsClient(ORIGIN, TOKEN, http).today()

    assert [request.url.host for request in adepthood.requests] == ["adepthood.example"]


@pytest.mark.parametrize(
    "handler",
    [
        _unreachable,
        Adepthood(500, text=HABIT_NAME),
        Adepthood(400, json={"detail": HABIT_NAME}),
        Adepthood(text=HABIT_NAME),
    ],
)
def test_an_error_says_only_its_code_and_does_not_hold_the_request(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> None:
    with pytest.raises(AdepthoodError) as failure:
        _complete(_client(handler))

    error = failure.value
    assert str(error) == error.code
    assert error.args == (error.code,)
    assert error.__cause__ is None
    assert error.__context__ is None
    for private in (TOKEN, HABIT_NAME):
        assert private not in repr(error)


def test_exactly_two_tools_are_offered_without_notes_or_units() -> None:
    tools = {
        tool.name: tool.input_schema
        for tool in asyncio.run(_server(Adepthood()).list_tools())
    }

    assert set(tools) == {"habits_today", "habit_event_record"}
    assert tools["habits_today"].get("properties", {}) == {}
    record = tools["habit_event_record"]
    assert set(record["properties"]) == {
        "habit_id",
        "kind",
        "occurred_at",
        "idempotency_key",
        "quantity",
    }
    assert set(record["required"]) == {
        "habit_id",
        "kind",
        "occurred_at",
        "idempotency_key",
    }
    assert record["properties"]["habit_id"]["type"] == "integer"
    assert "completion" in json.dumps(record)
    assert "intentional_rest" not in json.dumps(record)
    assert "skip" not in json.dumps(record)


def test_habits_today_returns_adepthoods_answer_unchanged() -> None:
    adepthood = Adepthood(json=TODAY)

    assert _call(_server(adepthood), "habits_today", {}) == TODAY
    assert [request.url.path for request in adepthood.requests] == [
        "/agents/habits/today"
    ]


@pytest.mark.parametrize(
    ("occurred_at", "day"),
    [
        ("2026-12-17T23:58:00-08:00", "2026-12-17"),
        ("2026-12-18T00:02:00-08:00", "2026-12-18"),
        ("2026-12-18T07:58:00+00:00", "2026-12-18"),
        ("2026-12-18T07:58:00Z", "2026-12-18"),
        ("2026-12-17T23:58:00+14:00", "2026-12-17"),
    ],
)
def test_an_event_belongs_to_the_callers_local_day(occurred_at: str, day: str) -> None:
    adepthood = Adepthood()

    answer = _record(adepthood, occurred_at=occurred_at)

    assert adepthood.sent == {"completed_on": day, "did_complete": True}
    assert answer == RECEIPT


@pytest.mark.parametrize(
    ("event", "body"),
    [
        ({"kind": "completion"}, {"did_complete": True}),
        (
            {"kind": "completion", "quantity": 10},
            {"did_complete": True, "completed_units": 10.0},
        ),
        (
            {"kind": "partial", "quantity": 2.5},
            {"did_complete": True, "completed_units": 2.5},
        ),
        ({"kind": "miss"}, {"did_complete": False}),
        ({"kind": "miss", "quantity": None}, {"did_complete": False}),
    ],
)
def test_each_kind_becomes_one_completion_request(
    event: dict[str, Any], body: dict[str, Any]
) -> None:
    adepthood = Adepthood()

    _record(adepthood, **event)

    (request,) = adepthood.requests
    assert request.method == "POST"
    assert request.url.path == "/agents/habits/12/completions"
    assert request.headers["Idempotency-Key"] == "sit-2026-12-17"
    assert adepthood.sent == {"completed_on": "2026-12-17"} | body


@pytest.mark.parametrize(
    ("event", "code"),
    [
        ({"occurred_at": "2026-12-17T23:58:00"}, "occurred_at_offset_required"),
        ({"kind": "partial"}, "quantity_required"),
        ({"kind": "miss", "quantity": 1}, "quantity_not_allowed"),
        ({"kind": "miss", "quantity": 0}, "quantity_not_allowed"),
        ({"kind": "completion", "quantity": 0}, "quantity_must_be_positive"),
        ({"kind": "completion", "quantity": -1}, "quantity_must_be_positive"),
        ({"kind": "partial", "quantity": 0}, "quantity_must_be_positive"),
        ({"kind": "partial", "quantity": "inf"}, "quantity_must_be_positive"),
        ({"kind": "partial", "quantity": "nan"}, "quantity_must_be_positive"),
        ({"idempotency_key": ""}, "idempotency_key_required"),
        ({"idempotency_key": " \t "}, "idempotency_key_required"),
        ({"idempotency_key": "sit\r\nX-Other: 1"}, "idempotency_key_invalid"),
        ({"idempotency_key": "caf\u00e9"}, "idempotency_key_invalid"),
        ({"idempotency_key": "k" * 201}, "idempotency_key_invalid"),
    ],
)
def test_an_event_adepthood_cannot_hold_is_refused_before_it_is_sent(
    event: dict[str, Any], code: str
) -> None:
    adepthood = Adepthood()

    with pytest.raises(ToolError, match=rf": {code}$"):
        _record(adepthood, **event)

    assert not adepthood.requests


def test_the_idempotency_key_is_sent_without_surrounding_space() -> None:
    adepthood = Adepthood()

    _record(adepthood, idempotency_key="  evening sit 1  ")

    assert adepthood.requests[0].headers["Idempotency-Key"] == "evening sit 1"


@pytest.mark.parametrize(
    ("handler", "code"),
    [
        (Adepthood(404, json={"detail": "habit_not_found"}), "habit_not_found"),
        (Adepthood(409, json={"detail": "idempotency_key_reused"}), None),
        (Adepthood(401, content=b""), "unauthorized"),
        (_unreachable, "adepthood_unavailable"),
    ],
)
def test_a_tool_reports_adepthoods_refusal_by_its_code_alone(
    handler: Callable[[httpx2.Request], httpx2.Response], code: str | None
) -> None:
    server = _server(handler)

    calls: dict[str, dict[str, Any]] = {"habits_today": {}, "habit_event_record": EVENT}
    for tool, arguments in calls.items():
        with pytest.raises(ToolError) as refusal:
            _call(server, tool, arguments)

        assert str(refusal.value) == (
            f"Error executing tool {tool}: {code or 'idempotency_key_reused'}"
        )
        assert TOKEN not in str(refusal.value)


def test_arguments_of_the_wrong_shape_are_not_repeated_back() -> None:
    adepthood = Adepthood()

    for changes in (
        {"habit_id": "a private sentence"},
        {"kind": "intentional_rest"},
        {"occurred_at": "a private sentence"},
    ):
        with pytest.raises(ToolError) as refusal:
            _record(adepthood, **changes)

        assert str(refusal.value) == "invalid_tool_arguments"
    assert not adepthood.requests
