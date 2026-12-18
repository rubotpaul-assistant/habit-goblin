"""Tools for a person who signed in with Adepthood, whose habits Adepthood holds.

Every tool call is one HTTPS request to Adepthood made with that person's own
access token. Nothing is stored here. See docs/adr/0002.
"""

import math
import re
from collections.abc import Callable
from datetime import date, datetime
from enum import StrEnum
from typing import Any, TypeVar

import httpx2
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

_UNAVAILABLE = "adepthood_unavailable"
_REJECTED = "adepthood_rejected"
_CODE_BY_STATUS = {
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    429: "rate_limited",
}
_FIRST_ERROR_STATUS = 400
_FIRST_SERVER_ERROR_STATUS = 500
# Adepthood names a refusal with a short code. Any other text it sends could
# hold a habit name, so it is never passed on.
_STABLE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# An idempotency key travels as an HTTP header, which carries printable ASCII.
_HEADER_SAFE_KEY = re.compile(r"[\x20-\x7e]{1,200}")
_ResultT = TypeVar("_ResultT")


class AdepthoodError(Exception):
    """Adepthood refused a request or could not be reached.

    The message is the stable code alone: no response text, no habit name and
    no token.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# A miss, a rest and a skip are not kinds here. Adepthood has no agreed record
# for them yet (ADR 0002), so they are not offered where they could not be
# kept. This is a comment, not the docstring, because the docstring is shown to
# the assistant in the tool's schema.
class CompletionKind(StrEnum):
    """What Adepthood can record for one habit on one day."""

    COMPLETION = "completion"
    PARTIAL = "partial"


def _decoded(response: httpx2.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


def _refusal_code(response: httpx2.Response) -> str:
    body = _decoded(response)
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str) and _STABLE_CODE.fullmatch(detail):
        return detail
    return _CODE_BY_STATUS.get(response.status_code, _REJECTED)


class AdepthoodHabitsClient:
    """Read and record one person's habits through Adepthood's HTTP API."""

    def __init__(self, origin: str, access_token: str, http: httpx2.Client) -> None:
        self._origin = origin
        self._authorization = f"Bearer {access_token}"
        self._http = http

    def today(self) -> dict[str, Any]:
        """Return the habits Adepthood shows today, exactly as it answers."""
        return self._call("GET", "/agents/habits/today")

    def record_completion(
        self,
        *,
        habit_id: int,
        completed_on: date,
        completed_units: float | None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Record one day of a habit and return Adepthood's receipt."""
        body: dict[str, Any] = {"completed_on": completed_on.isoformat()}
        if completed_units is not None:
            body["completed_units"] = completed_units
        return self._call(
            "POST",
            f"/agents/habits/{habit_id}/completions",
            body=body,
            headers={"Idempotency-Key": idempotency_key},
        )

    def _call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        # Each error is raised outside an ``except`` block. A chained httpx
        # error would keep the request, and its Authorization header, reachable.
        response = self._send(method, path, body, headers or {})
        if response is None:
            raise AdepthoodError(_UNAVAILABLE)
        if response.status_code >= _FIRST_SERVER_ERROR_STATUS:
            # A fault on Adepthood's side is not a refusal of this request.
            raise AdepthoodError(_UNAVAILABLE)
        if response.status_code >= _FIRST_ERROR_STATUS:
            raise AdepthoodError(_refusal_code(response))
        answer = _decoded(response) if response.is_success else None
        if not isinstance(answer, dict):
            raise AdepthoodError(_UNAVAILABLE)
        return answer

    def _send(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        headers: dict[str, str],
    ) -> httpx2.Response | None:
        try:
            return self._http.request(
                method,
                self._origin + path,
                json=body,
                headers={"Authorization": self._authorization} | headers,
            )
        except httpx2.HTTPError:
            return None


def _adepthood_call(operation: Callable[[], _ResultT]) -> _ResultT:
    try:
        return operation()
    except AdepthoodError as error:
        raise ToolError(error.code) from None


def _header_key(idempotency_key: str) -> str:
    key = idempotency_key.strip()
    if not key:
        raise ToolError("idempotency_key_required")
    if not _HEADER_SAFE_KEY.fullmatch(key):
        raise ToolError("idempotency_key_invalid")
    return key


def _completed_units(kind: CompletionKind, quantity: float | None) -> float | None:
    if quantity is None:
        if kind is CompletionKind.PARTIAL:
            raise ToolError("quantity_required")
        return None
    if not (math.isfinite(quantity) and quantity > 0):
        raise ToolError("quantity_must_be_positive")
    return quantity


def register_adepthood_tools(
    server: MCPServer[None], client: AdepthoodHabitsClient
) -> MCPServer[None]:
    """Register the two tools whose meaning Adepthood's records can hold."""

    @server.tool(name="habits_today")
    def today() -> dict[str, Any]:
        """List today's habits from the person's Adepthood account.

        The answer is Adepthood's own: the account's time zone and local date,
        and for each habit its id, name, stage, streak, the units logged today
        and its goals with their target and unit.
        """
        return _adepthood_call(client.today)

    @server.tool(name="habit_event_record")
    def record_event(
        habit_id: int,
        kind: CompletionKind,
        occurred_at: datetime,
        idempotency_key: str,
        quantity: float | None = None,
    ) -> dict[str, Any]:
        """Record a completion or a partial in the person's Adepthood account.

        Use a habit_id from habits_today. occurred_at must carry a UTC offset;
        its calendar date in that offset is the day recorded. quantity is in
        the unit of the habit's goals: optional for a completion and required
        for a partial. Adepthood chooses which of the habit's goals it counts
        toward. Repeating a call with the same idempotency_key does not record
        it twice.
        """
        if occurred_at.utcoffset() is None:
            raise ToolError("occurred_at_offset_required")
        key = _header_key(idempotency_key)
        units = _completed_units(kind, quantity)
        return _adepthood_call(
            lambda: client.record_completion(
                habit_id=habit_id,
                completed_on=occurred_at.date(),
                completed_units=units,
                idempotency_key=key,
            )
        )

    return server
