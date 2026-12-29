"""One person's habits in Adepthood, read and recorded over its HTTP API.

Every request carries the one-minute signed note the account service made for
that person. Nothing here is stored or logged. See docs/adr/0002.
"""

import logging
import re
import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Literal, TypeVar
from zoneinfo import ZoneInfo

import httpx2
from pydantic import BaseModel, FiniteFloat, ValidationError

from habit_goblin.errors import ErrorCode, HabitGoblinError

UNAVAILABLE = (
    f"{ErrorCode.ADEPTHOOD_UNAVAILABLE}: Adepthood didn't answer, and this person's "
    "habits are kept there, so nothing is shown in their place. Try again in a "
    "moment. If something was being recorded, send it again with the same "
    "idempotency_key, so it can't count twice."
)
# The gateway stops a tool process after 20 seconds. Everything asked of Adepthood
# for one call, the access check included, has to end before that.
_BUDGET = 15.0
_CONNECT = 3.0
_ANSWER = 5.0
_CHECK = 3.0
# Somebody who keeps their own list here shouldn't wait long for Adepthood to be down.
_BRIEF_CONNECT = 1.0
_BRIEF_CHECK = 2.0
_FIRST_SERVER_ERROR = 500
_REJECTED = "adepthood_rejected"
_CODE_BY_STATUS = {403: "forbidden", 404: "not_found", 429: "rate_limited"}
_UNAUTHORIZED = 401
# Adepthood names a refusal with a short code. Any other text it sends could hold a
# habit name, so it is never passed on.
_STABLE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")

Status = Literal["done", "partly", "open", "not_due", "limit"]


class AdepthoodUnavailableError(HabitGoblinError):
    """Adepthood could not be reached, or gave no answer that can be read."""

    def __init__(self) -> None:
        super().__init__(UNAVAILABLE)


class AdepthoodRefusalError(HabitGoblinError):
    """Adepthood understood and said no. The message is its stable code alone."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Access(BaseModel):
    """What the note opens: this account's habits, on days in this time zone."""

    timezone: ZoneInfo


class Goal(BaseModel):
    """One tier of a habit's goals."""

    tier: str
    target: FiniteFloat
    target_unit: str
    frequency: FiniteFloat
    frequency_unit: str
    days_of_week: tuple[str, ...] | None = None
    is_additive: bool = True


class HabitDay(BaseModel):
    """One habit on the day that was asked about."""

    habit_id: int
    name: str
    stage: str | int | None = None
    is_carryover: bool = False
    start_date: date
    streak: int
    day_units: FiniteFloat
    period_units: FiniteFloat
    status: Status
    goals: tuple[Goal, ...]


class Today(BaseModel):
    """The habits the app shows, in the app's order, on the account's own day."""

    timezone: ZoneInfo
    local_date: date
    habits: tuple[HabitDay, ...]


class LoggedDay(BaseModel):
    """What was logged for one habit on one local day."""

    local_day: date
    units: FiniteFloat
    done: bool


class HabitDays(BaseModel):
    """The days with something logged for one habit, oldest first."""

    habit_id: int
    name: str
    is_limit: bool
    days: tuple[LoggedDay, ...]


class Days(BaseModel):
    """A range of days for each habit that was asked about."""

    timezone: ZoneInfo
    habits: tuple[HabitDays, ...]


class Receipt(BaseModel):
    """What Adepthood recorded, and what the day came to."""

    habit_id: int
    local_day: date
    status: Status
    streak: int
    day_units: FiniteFloat
    reason_code: str | None = None


class _Refusal(BaseModel):
    """The shape of every refusal Adepthood itself makes."""

    detail: object


_AnswerT = TypeVar("_AnswerT", bound=BaseModel)


def open_http(
    origin: str, note: str, transport: httpx2.BaseTransport | None = None
) -> httpx2.Client:
    """Open the connection that carries one person's note to one origin.

    It follows no redirect and reads no proxy or netrc setting, so the note goes
    nowhere else.
    """
    # The library's own request lines hold habit ids and dates.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    return httpx2.Client(
        base_url=origin,
        headers={"Authorization": f"Bearer {note}"},
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )


class AdepthoodClient:
    """Read and record the habits of the person a note names."""

    def __init__(
        self,
        http: httpx2.Client,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._monotonic = monotonic
        self._deadline = monotonic() + _BUDGET

    def access(self, *, briefly: bool = False) -> Access:
        """Ask whether this account's habits may be used here.

        ``briefly`` gives up sooner, for a person whose own list is the likely answer.
        """
        patience = (_BRIEF_CHECK, _BRIEF_CONNECT) if briefly else (_CHECK, _CONNECT)
        return self._get(Access, "/agents/habits/access", {}, *patience)

    def today(self, on: date | None = None) -> Today:
        """Return the habits shown on the account's today, or on an earlier day."""
        params = {} if on is None else {"on": on.isoformat()}
        return self._get(Today, "/agents/habits/today", params)

    def days(self, first: date, last: date, habit_id: int | None = None) -> Days:
        """Return the logged days from the first to the last, both included."""
        params = {"from": first.isoformat(), "to": last.isoformat()}
        if habit_id is not None:
            params["habit_id"] = str(habit_id)
        return self._get(Days, "/agents/habits/days", params)

    def record(
        self, habit_id: int, occurred_at: datetime, units: float | None, key: str
    ) -> Receipt:
        """Record a day's goal, or an amount, once for one idempotency key."""
        body: dict[str, str | float] = {"occurred_at": occurred_at.isoformat()}
        if units is not None:
            body["completed_units"] = units
        request = self._http.build_request(
            "POST",
            f"/agents/habits/{habit_id}/completions",
            json=body,
            headers={"Idempotency-Key": key},
            timeout=self._timeout(_ANSWER),
        )
        return self._answer(Receipt, request)

    def _get(
        self,
        shape: type[_AnswerT],
        path: str,
        params: dict[str, str],
        patience: float = _ANSWER,
        connect: float = _CONNECT,
    ) -> _AnswerT:
        timeout = self._timeout(patience, connect)
        request = self._http.build_request("GET", path, params=params, timeout=timeout)
        return self._answer(shape, request)

    def _timeout(self, patience: float, connect: float = _CONNECT) -> httpx2.Timeout:
        left = self._deadline - self._monotonic()
        if left <= 0:
            raise AdepthoodUnavailableError
        return httpx2.Timeout(min(patience, left), connect=min(connect, left))

    def _answer(self, shape: type[_AnswerT], request: httpx2.Request) -> _AnswerT:
        # Each error is raised outside an ``except`` block. A chained one would keep
        # the request and its note, or the answer's own text, reachable.
        response = self._send(request)
        if response is None or not response.is_success:
            raise _failure(response)
        answer = _read(shape, response)
        if answer is None:
            raise AdepthoodUnavailableError
        return answer

    def _send(self, request: httpx2.Request) -> httpx2.Response | None:
        try:
            return self._http.send(request)
        except httpx2.HTTPError:
            return None


def _read(shape: type[_AnswerT], response: httpx2.Response) -> _AnswerT | None:
    try:
        return shape.model_validate_json(response.content)
    except ValidationError:
        return None


def _failure(response: httpx2.Response | None) -> HabitGoblinError:
    """Tell Adepthood's own refusal from an outage or somebody else's error page."""
    if response is None or response.status_code >= _FIRST_SERVER_ERROR:
        return AdepthoodUnavailableError()
    refusal = _read(_Refusal, response)
    # The note was made moments ago for this very call, so a 401 says that the two
    # services disagree, not that the person did anything wrong.
    if refusal is None or response.status_code == _UNAUTHORIZED:
        return AdepthoodUnavailableError()
    if isinstance(refusal.detail, str) and _STABLE_CODE.fullmatch(refusal.detail):
        return AdepthoodRefusalError(refusal.detail)
    return AdepthoodRefusalError(_CODE_BY_STATUS.get(response.status_code, _REJECTED))
