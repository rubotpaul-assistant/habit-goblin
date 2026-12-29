"""Whose list answers: the person's own, or the one in their Adepthood account."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from habit_goblin.adepthood import AdepthoodClient, open_http
from habit_goblin.adepthood_habits import MANAGED
from habit_goblin.linked import NOTICE, Link, LinkedHabitServer
from habit_goblin.mcp import register_tools
from habit_goblin.repository import InMemoryHabitRepository
from habit_goblin.service import HabitService
from habit_goblin.workshop import MARKER
from tests.fake_adepthood import ACCESS, NOTE, NOW, ORIGIN, PACIFIC, FakeAdepthood
from tests.test_workshop_transport import load

if TYPE_CHECKING:
    from collections.abc import Callable

OWNER = "owner-a"
TODAY = ("habits_today", {"timezone": PACIFIC})
CHECK_OFF = {
    "kind": "completion",
    "occurred_at": "2026-12-20T04:15:00Z",
    "idempotency_key": "card-1",
}
EVENT_CHANGE = {"event_id": "e", "expected_version": 0, "idempotency_key": "k"}
AT = {"local_time": "08:00", "timezone": PACIFIC}
# Everything done in the Adepthood app, with arguments that would otherwise work.
MANAGED_CALLS: dict[str, dict[str, Any]] = {
    "habit_create": {
        "name": "Read",
        "start_date": "2026-12-01",
        "target": 1,
        "target_unit": "page",
        "frequency_unit": "per_day",
    },
    "habit_patch": {"patch": {"name": "Read"}},
    "habit_transition": {"transition": "pause", "occurred_at": "2026-12-20T04:15:00Z"},
    "habit_event_correct": CHECK_OFF | EVENT_CHANGE,
    "habit_event_delete": EVENT_CHANGE,
    "habit_review_record": {
        "energy_answer": "a",
        "friction_answer": "b",
        "decision": "keep",
        "reviewed_at": "2026-12-20T04:15:00Z",
        "idempotency_key": "k",
    },
    "habit_reviews_list": {},
    "habit_review_get": {"review_id": "r"},
    "habit_review_reflection_purge": {"review_id": "r"},
    "habit_reminder_create": AT | {"idempotency_key": "k"},
    "habit_reminders_list": {},
    "habit_reminder_update": AT | EVENT_CHANGE | {"reminder_id": "r"},
    "habit_reminder_delete": EVENT_CHANGE | {"reminder_id": "r"},
    "habit_cadence_history": {},
    "habit_lifecycle_history": {},
}


class Account:
    """One person's own list, their Adepthood account, and the server between."""

    def __init__(self, folder: Path) -> None:
        self.marker = folder / MARKER
        self.adepthood = FakeAdepthood()
        self.linked_id = self.adepthood.add(12, "Sit")
        self.own = HabitService(InMemoryHabitRepository(), clock=lambda: NOW)
        self.own_id = str(
            self.call("habit_create", **MANAGED_CALLS["habit_create"], linked=False)[
                "id"
            ]
        )

    def ask(
        self,
        tool: str,
        arguments: dict[str, Any],
        client: AdepthoodClient | None = None,
        *,
        linked: bool = True,
    ) -> CallToolResult:
        """Call one tool in a server of its own, as the gateway does."""
        server = LinkedHabitServer(name="test", version="0")
        register_tools(server, self.own, lambda: OWNER, lambda: NOW)
        if linked:
            client = client or self.adepthood.client()
            server.follow(Link(client, self.marker, lambda: OWNER, lambda: NOW))
        result = asyncio.run(server.call_tool(tool, arguments))
        assert isinstance(result, CallToolResult)
        return result

    def call(self, tool: str, *, linked: bool = True, **arguments: Any) -> Any:
        """Call one tool and return its data."""
        return self.ask(tool, arguments, linked=linked).structured_content

    def names(self, client: AdepthoodClient | None = None) -> list[str]:
        """Return the names that today's answer shows."""
        data = self.ask(*TODAY, client).structured_content
        assert isinstance(data, dict)
        return [item["habit"]["name"] for item in data["habits"]]


@pytest.fixture
def account(tmp_path: Path) -> Account:
    """Start with one habit on each list."""
    return Account(tmp_path)


def _refusing(status: int, code: str) -> Callable[[FakeAdepthood], AdepthoodClient]:
    def client(adepthood: FakeAdepthood) -> AdepthoodClient:
        adepthood.refuse[ACCESS] = (status, code)
        return adepthood.client()

    return client


def _failing(answer: object) -> Callable[[FakeAdepthood], AdepthoodClient]:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if isinstance(answer, httpx2.Response):
            return answer
        raise httpx2.ConnectTimeout("no answer", request=request)

    transport = httpx2.MockTransport(respond)
    return lambda _: AdepthoodClient(open_http(ORIGIN, NOTE, transport))


OWN_LIST = [
    _refusing(403, "not_linked"),
    _refusing(403, "not_allowed"),
    _refusing(404, "agent_habits_not_found"),
    _refusing(404, "Not Found"),
]
OUTAGES = [
    _failing(None),
    _failing(httpx2.Response(500)),
    _failing(httpx2.Response(503, json={"detail": "keys_unavailable"})),
    _failing(httpx2.Response(404, json={"message": "Application not found"})),
    _refusing(401, "unauthorized"),
    _refusing(403, "insufficient_scope"),
    _refusing(429, "rate_limited"),
]


def test_linked_and_allowed_shows_adepthoods_list(account: Account) -> None:
    assert account.names() == ["Sit"]
    assert account.names(OWN_LIST[0](account.adepthood)) == ["Read"]


@pytest.mark.parametrize("client", OWN_LIST)
def test_everybody_else_keeps_their_own_list_and_it_comes_back(
    account: Account, client: Callable[[FakeAdepthood], AdepthoodClient]
) -> None:
    before = account.own.export_owner_data(owner_id=OWNER)
    account.names()
    assert account.marker.exists()

    assert account.names(client(account.adepthood)) == ["Read"]
    assert not account.marker.exists()
    assert account.own.export_owner_data(owner_id=OWNER) == before
    # An outage after that is nothing to them either.
    assert account.names(OUTAGES[0](account.adepthood)) == ["Read"]


@pytest.mark.parametrize("outage", OUTAGES)
def test_an_outage_never_swaps_the_lists(
    account: Account, outage: Callable[[FakeAdepthood], AdepthoodClient]
) -> None:
    assert account.names(outage(account.adepthood)) == ["Read"]
    account.adepthood.refuse.clear()
    account.names()
    before = account.own.export_owner_data(owner_id=OWNER)

    for tool, arguments in (
        TODAY,
        ("habit_show_dashboard", {}),
        ("habit_event_record", CHECK_OFF | {"habit_id": account.own_id}),
        ("habit_create", MANAGED_CALLS["habit_create"]),
    ):
        with pytest.raises(ToolError, match=r"^adepthood_unavailable: "):
            account.ask(tool, arguments, outage(account.adepthood))

    assert account.marker.exists()
    assert account.own.export_owner_data(owner_id=OWNER) == before
    assert not account.adepthood.posts


def test_a_missing_note_never_swaps_the_lists(account: Account) -> None:
    """The account service can fail to sign one. That says nothing about the person."""

    def ask() -> CallToolResult:
        server = LinkedHabitServer(name="test", version="0")
        register_tools(server, account.own, lambda: OWNER, lambda: NOW)
        server.follow(Link(None, account.marker, lambda: OWNER, lambda: NOW))
        result = asyncio.run(server.call_tool(*TODAY))
        assert isinstance(result, CallToolResult)
        return result

    data = ask().structured_content
    assert data is not None
    assert [item["habit"]["name"] for item in data["habits"]] == ["Read"]
    account.names()
    with pytest.raises(ToolError, match=r"^adepthood_unavailable: "):
        ask()
    assert account.marker.exists()


def test_somebody_with_their_own_list_waits_less(account: Account) -> None:
    waits: list[dict[str, float]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        waits.append(request.extensions["timeout"])
        raise httpx2.ConnectTimeout("no answer", request=request)

    def client() -> AdepthoodClient:
        return AdepthoodClient(open_http(ORIGIN, NOTE, httpx2.MockTransport(respond)))

    assert account.names(client()) == ["Read"]
    account.ask("habit_create", MANAGED_CALLS["habit_create"], client())
    account.names()
    with pytest.raises(ToolError):
        account.names(client())
    looking, *patient = [wait["connect"] + wait["read"] for wait in waits]
    assert looking <= 3
    assert patient == [6, 6]


def test_an_answer_lost_after_the_check_is_not_reported_as_a_sure_no(
    account: Account,
) -> None:
    """The card takes "Error executing tool" to mean that nothing was saved."""
    account.adepthood.answers = [httpx2.Response(502)]

    with pytest.raises(ToolError) as lost:
        account.call("habit_event_record", **CHECK_OFF, habit_id=account.linked_id)

    assert str(lost.value).startswith("adepthood_unavailable: ")
    assert lost.value.__cause__ is None
    with pytest.raises(ToolError, match=r"^Error executing tool .*: habit_not_found$"):
        unknown = CHECK_OFF | {"habit_id": "adepthood-99", "idempotency_key": "2"}
        account.call("habit_event_record", **unknown)


def test_a_habit_is_not_found_on_the_other_list(account: Account) -> None:
    for tool, arguments in (("habit_get", {}), ("habit_event_record", CHECK_OFF)):
        with pytest.raises(ToolError, match=r": habit_not_found$"):
            account.call(tool, **arguments, habit_id=account.own_id)
        with pytest.raises(ToolError, match=r": habit_not_found$"):
            account.call(tool, **arguments, habit_id=account.linked_id, linked=False)
    assert account.own.list_events(owner_id=OWNER, habit_id=account.own_id) == []
    assert not account.adepthood.posts


@pytest.mark.parametrize(("tool", "arguments"), MANAGED_CALLS.items())
def test_what_only_the_app_does_is_refused_and_written_nowhere(
    account: Account, tool: str, arguments: dict[str, Any]
) -> None:
    before = account.own.export_owner_data(owner_id=OWNER)

    for habit_id in (account.own_id, account.linked_id):
        with pytest.raises(ToolError) as refusal:
            account.call(tool, **arguments, habit_id=habit_id)
        assert str(refusal.value) == MANAGED

    assert MANAGED.startswith("managed_in_adepthood: ")
    assert account.own.export_owner_data(owner_id=OWNER) == before
    assert {path for _, path, _, _ in account.adepthood.requests} == {ACCESS}


def test_every_tool_is_answered_refused_or_about_the_own_list(account: Account) -> None:
    """A new tool lands among the refused ones until someone decides."""
    server = register_tools(
        LinkedHabitServer(name="test"), account.own, lambda: OWNER, lambda: NOW
    )
    names = {tool.name for tool in asyncio.run(server.list_tools())}

    assert names - MANAGED_CALLS.keys() == {
        "habit_event_record",
        "habit_events_list",
        "habit_export_data",
        "habit_get",
        "habit_list",
        "habit_show_dashboard",
        "habit_show_history",
        "habits_today",
        "reminders_due",
    }


def test_the_export_is_always_what_habit_goblin_holds(account: Account) -> None:
    data = account.call("habit_export_data")

    assert [record["habit"]["name"] for record in data["habits"]] == ["Read"]
    assert not account.adepthood.requests


@pytest.mark.parametrize("tool", ["habits_today", "habit_show_dashboard"])
def test_linked_but_not_allowed_is_told_where_the_switch_is(
    account: Account, tool: str
) -> None:
    arguments = {"timezone": PACIFIC}
    plain = account.ask(tool, arguments, linked=False)
    client = _refusing(403, "not_allowed")(account.adepthood)

    told = account.ask(tool, arguments, client)

    assert plain.structured_content is not None
    assert told.structured_content == plain.structured_content | {"notice": NOTICE}
    assert told.content[:-1] == plain.content
    assert isinstance(told.content[-1], TextContent)
    assert told.content[-1].text == NOTICE


def test_nobody_else_and_no_other_tool_mentions_the_switch(account: Account) -> None:
    for client in (OWN_LIST[0], *OWN_LIST[2:], *OUTAGES):
        answer = account.ask(*TODAY, client(account.adepthood))
        assert NOTICE not in answer.model_dump_json()
        account.adepthood.refuse.clear()
    not_allowed = _refusing(403, "not_allowed")(account.adepthood)
    for tool in ("habit_list", "habit_show_history", "reminders_due"):
        assert NOTICE not in account.ask(tool, {}, not_allowed).model_dump_json()


def test_the_cards_own_steps_check_a_habit_off_once(account: Account) -> None:
    """Follow the page: list what is open, look again, record, then draw."""
    adepthood = account.adepthood

    def is_done(item: dict[str, Any]) -> bool:
        return any(event["kind"] == "completion" for event in item["observations"])

    listed = account.call(*TODAY[:1], **TODAY[1])["habits"]
    (open_item,) = [item for item in listed if item["due"] and not is_done(item)]
    chosen = CHECK_OFF | {"habit_id": str(open_item["habit"]["id"])}
    for _ in range(2):
        saved = account.call("habit_event_record", **chosen)
        assert saved["occurred_at"] == CHECK_OFF["occurred_at"]

    (item,) = account.call(*TODAY[:1], **TODAY[1])["habits"]
    assert is_done(item)
    assert list(adepthood.units[12].values()) == [10.0]
    card = account.call("habit_show_dashboard")
    assert card["main"] == {"value": "1 of 1", "label": "done today"}
    (series,) = account.call("habit_show_history")["series"]
    assert series["done"] == ["2026-12-19"]


def _run(
    folder: Path,
    origin: str,
    tool: str,
    arguments: dict[str, Any],
    note: str | None = NOTE,
) -> Any:
    """Call one tool in a real tool process, started the way the gateway does."""
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "habit_goblin.workshop"],
        cwd=folder,
        env={
            "WORKSHOP_DATA_DIR": str(folder),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "ADEPTHOOD_ORIGIN": origin,
            **({"WORKSHOP_ASSERTION": note} if note else {}),
        },
    )

    async def call() -> CallToolResult:
        async with stdio_client(parameters) as pipes, ClientSession(*pipes) as client:
            await client.initialize()
            return await client.call_tool(tool, arguments)

    return asyncio.run(call())


def test_a_tool_process_serves_adepthood_and_keeps_one_empty_file(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    adepthood = FakeAdepthood()
    habit_id = adepthood.add(12, "Morning sit")
    adepthood.log(12, 2.0)

    with adepthood.on_loopback() as origin:
        shown = _run(tmp_path, origin, *TODAY)
        saved = _run(
            tmp_path, origin, "habit_event_record", CHECK_OFF | {"habit_id": habit_id}
        )
        refused = _run(tmp_path, origin, "habit_create", MANAGED_CALLS["habit_create"])
        unseen = _run(tmp_path, origin, "habit_export_data", {})
    gone = _run(tmp_path, origin, *TODAY)

    assert shown.structured_content["habits"][0]["habit"]["name"] == "Morning sit"
    assert saved.structured_content["status"] == "done"
    assert refused.is_error
    assert refused.content[0].text == MANAGED
    assert unseen.structured_content["habits"] == []
    assert gone.is_error
    assert gone.content[0].text.startswith("adepthood_unavailable: ")
    assert set(adepthood.notes) == {f"Bearer {NOTE}"}
    assert (tmp_path / MARKER).read_bytes() == b""
    left = b"".join(
        path.name.encode() + path.read_bytes() for path in tmp_path.rglob("*")
    )
    said = capfd.readouterr()
    logged = (said.out + said.err).encode()
    for private in (NOTE, "Morning sit", "adepthood-12", "habits/12", "minutes"):
        assert private.encode() not in left
        assert private.encode() not in logged


def test_the_gateway_starts_a_tool_process_that_can_use_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both sides must agree on the two names in the environment."""
    adepthood = FakeAdepthood()
    adepthood.add(12, "Morning sit")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    gateway = load(ADEPTHOOD_ORIGIN=ORIGIN)
    monkeypatch.setattr(
        gateway, "COMMAND", [sys.executable, "-m", "habit_goblin.workshop"]
    )
    monkeypatch.setattr(gateway, "DATA", tmp_path)
    params = {"name": TODAY[0], "arguments": TODAY[1]}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}

    with adepthood.on_loopback() as origin:
        monkeypatch.setattr(gateway, "ADEPTHOOD", origin)
        linked = gateway.invoke(message, "account", "2025-06-18", NOTE)
        plain = gateway.invoke(message, "other", "2025-06-18")

    (item,) = linked["result"]["structuredContent"]["habits"]
    assert item["habit"]["name"] == "Morning sit"
    assert plain["result"]["structuredContent"]["habits"] == []


def test_a_tool_process_without_a_note_never_asks(tmp_path: Path) -> None:
    adepthood = FakeAdepthood()
    with adepthood.on_loopback() as origin:
        own = _run(tmp_path, origin, *TODAY, note=None)
        assert own.structured_content["habits"] == []
        assert not (tmp_path / MARKER).exists()
        (tmp_path / MARKER).touch()
        missing = _run(tmp_path, origin, *TODAY, note=None)

    assert missing.is_error
    assert missing.content[0].text.startswith("adepthood_unavailable: ")
    assert not adepthood.requests
