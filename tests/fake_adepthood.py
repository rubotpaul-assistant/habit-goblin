"""A made-up Adepthood that keeps habits in memory and follows the agreed contract.

It answers through httpx2's mock transport, or on a loopback port for a real tool
process. It decides days, goals and retries itself, as Adepthood does.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

import httpx2

from habit_goblin.adepthood import AdepthoodClient, open_http

if TYPE_CHECKING:
    from collections.abc import Iterator

ORIGIN = "https://adepthood.example"
NOTE = "header.claims.signature"
PACIFIC = "America/Los_Angeles"
# Saturday evening in Los Angeles, and Sunday already in UTC.
NOW = datetime(2026, 12, 20, 4, 30, tzinfo=UTC)
ACCESS = "/agents/habits/access"
OPEN_DAYS = 7


def goal(target: float = 10.0, tier: str = "clear", **changes: Any) -> dict[str, Any]:
    """Make one goal in the contract's shape."""
    return {
        "tier": tier,
        "target": target,
        "target_unit": "minutes",
        "frequency": 1.0,
        "frequency_unit": "per_day",
        "days_of_week": None,
        "is_additive": True,
    } | changes


class RefusedError(Exception):
    """An HTTP refusal with its stable code."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class FakeAdepthood:
    """One linked account's habits, on a clock that the test sets."""

    def __init__(self, zone: str = PACIFIC, now: datetime = NOW) -> None:
        self.zone = ZoneInfo(zone)
        self.now = now
        self.habits: dict[int, dict[str, Any]] = {}
        self.units: dict[int, dict[date, float]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.sent: dict[str, tuple[int, Any]] = {}
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        self.notes: list[str | None] = []
        self.refuse: dict[str, tuple[int, str]] = {}
        self.answers: list[httpx2.Response | Exception] = []

    @property
    def today(self) -> date:
        """Return the account's own day."""
        return self.now.astimezone(self.zone).date()

    @property
    def posts(self) -> list[tuple[str, dict[str, str], Any]]:
        """Return what was sent to be recorded."""
        return [
            (path, headers, body)
            for method, path, headers, body in self.requests
            if method == "POST"
        ]

    def add(self, number: int, name: str, *goals: dict[str, Any], **facts: Any) -> str:
        """Add a habit and return the id Habit Goblin gives it."""
        self.habits[number] = {
            "name": name,
            "stage": "beige",
            "is_carryover": False,
            "start_date": "2026-01-01",
            "streak": 3,
            "goals": list(goals or (goal(5.0, "low"), goal(10.0))),
        } | facts
        self.units[number] = {}
        return f"adepthood-{number}"

    def log(self, number: int, units: float, day: date | None = None) -> None:
        """Log an amount in the app, for today unless a day is given."""
        logged = self.units[number]
        logged[day or self.today] = logged.get(day or self.today, 0.0) + units

    def client(self) -> AdepthoodClient:
        """Return a client whose requests land here."""
        transport = httpx2.MockTransport(self._respond)
        return AdepthoodClient(open_http(ORIGIN, NOTE, transport), lambda: 0.0)

    @contextmanager
    def on_loopback(self) -> Iterator[str]:
        """Serve the same account to a real process, and yield the origin."""
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def _respond(self, request: httpx2.Request) -> httpx2.Response:
        status, body = self.handle(
            request.method,
            request.url.raw_path.decode(),
            dict(request.headers),
            request.content,
        )
        if self.answers and request.url.path != ACCESS:
            planned = self.answers.pop(0)
            if isinstance(planned, Exception):
                raise planned
            return planned
        return httpx2.Response(status, json=body)

    def handle(
        self, method: str, target: str, headers: dict[str, str], content: bytes
    ) -> tuple[int, dict[str, Any]]:
        """Answer one request with a status and a JSON body."""
        url = urlsplit(target)
        headers = {name.lower(): value for name, value in headers.items()}
        body = json.loads(content) if content else None
        self.requests.append((method, url.path, headers, body))
        self.notes.append(headers.get("authorization"))
        try:
            if headers.get("authorization") != f"Bearer {NOTE}":
                raise RefusedError(401, "unauthorized")
            if url.path in self.refuse:
                raise RefusedError(*self.refuse[url.path])
            return 200, self._route(url.path, dict(parse_qsl(url.query)), headers, body)
        except RefusedError as refusal:
            return refusal.status, {"detail": refusal.code}

    def _route(
        self, path: str, query: dict[str, str], headers: dict[str, str], body: Any
    ) -> dict[str, Any]:
        if path == ACCESS:
            scopes = ["habit:read", "habit:write"]
            return {"timezone": self.zone.key, "scopes": scopes}
        if path == "/agents/habits/today":
            return self._today(query)
        if path == "/agents/habits/days":
            return self._days(query)
        return self._record(int(path.split("/")[3]), headers["idempotency-key"], body)

    def _today(self, query: dict[str, str]) -> dict[str, Any]:
        day = date.fromisoformat(query["on"]) if "on" in query else self.today
        if day > self.today:
            raise RefusedError(400, "completion_date_in_future")
        return {
            "timezone": self.zone.key,
            "local_date": day.isoformat(),
            "habits": [
                {
                    "habit_id": number,
                    **habit,
                    "day_units": self.units[number].get(day, 0.0),
                    "period_units": self._week(number, day),
                    "status": self._status(number, day),
                }
                for number, habit in self.habits.items()
            ],
        }

    def _days(self, query: dict[str, str]) -> dict[str, Any]:
        first, last = (date.fromisoformat(query[name]) for name in ("from", "to"))
        if last > self.today or (last - first).days >= 366:
            raise RefusedError(400, "date_range_invalid")
        wanted = query.get("habit_id")
        return {
            "timezone": self.zone.key,
            "from": first.isoformat(),
            "to": last.isoformat(),
            "habits": [
                {
                    "habit_id": number,
                    "name": habit["name"],
                    "is_limit": self._is_limit(number),
                    "days": [
                        {
                            "local_day": day.isoformat(),
                            "units": units,
                            "done": units >= self._lowest(number),
                        }
                        for day, units in sorted(self.units[number].items())
                        if first <= day <= last
                    ],
                }
                for number, habit in self.habits.items()
                if wanted is None or int(wanted) == number
            ],
        }

    def _record(self, number: int, key: str, body: dict[str, Any]) -> dict[str, Any]:
        if key in self.receipts:
            if self.sent[key] != (number, body):
                raise RefusedError(409, "idempotency_key_reused")
            return self.receipts[key]
        if number not in self.habits:
            raise RefusedError(404, "habit_not_found")
        moment = datetime.fromisoformat(body["occurred_at"])
        day = moment.astimezone(self.zone).date()
        if day > self.today:
            raise RefusedError(400, "completion_date_in_future")
        if (self.today - day).days > OPEN_DAYS:
            raise RefusedError(400, "completion_date_too_old")
        units = body.get("completed_units")
        if units is None and self._is_limit(number):
            raise RefusedError(400, "amount_required")
        if units is None:
            already = self.units[number].get(day, 0.0)
            done = self._status(number, day) == "done"
            units = 0.0 if done else self._target(number) - already
        self.log(number, units, day)
        self.sent[key] = (number, body)
        self.receipts[key] = {
            "habit_id": number,
            "local_day": day.isoformat(),
            "status": self._status(number, day),
            "streak": 4,
            "day_units": self.units[number][day],
            "reason_code": "streak_incremented",
        }
        return self.receipts[key]

    def _is_limit(self, number: int) -> bool:
        return not all(item["is_additive"] for item in self.habits[number]["goals"])

    def _lowest(self, number: int) -> float:
        goals = self.habits[number]["goals"]
        return min((item["target"] for item in goals), default=1.0)

    def _target(self, number: int) -> float:
        goals = self.habits[number]["goals"]
        clear = (item["target"] for item in goals if item["tier"] == "clear")
        return max(next(clear, 0.0), self._lowest(number))

    def _week(self, number: int, day: date) -> float:
        monday = day - timedelta(days=day.weekday())
        logged = self.units[number].items()
        return sum(units for when, units in logged if monday <= when <= day)

    def _status(self, number: int, day: date) -> str:
        units = self.units[number].get(day, 0.0)
        if self._is_limit(number):
            return "limit"
        if units >= self._lowest(number):
            return "done"
        if units > 0:
            return "partly"
        return "open" if self._is_due(number, day) else "not_due"

    def _is_due(self, number: int, day: date) -> bool:
        first = next(iter(self.habits[number]["goals"]), goal())
        if first["days_of_week"] is not None:
            return f"{day:%a}" in first["days_of_week"]
        if first["frequency_unit"] == "per_week":
            return self._week(number, day) < first["target"] * first["frequency"]
        return True


def _handler(adepthood: FakeAdepthood) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            content = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            status, answer = adepthood.handle(
                self.command, self.path, dict(self.headers), content
            )
            body = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            self.do_GET()

        def log_message(self, format: str, *args: Any) -> None:
            """Stay quiet: the test reads what was asked from the account."""

    return Handler
