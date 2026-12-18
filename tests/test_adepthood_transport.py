"""Contract for the optional Adepthood resource of the Workshop transport."""

import asyncio
import http.client
import importlib.util
import json
import os
import shlex
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.test_workshop_transport import ENVIRONMENT, GATEWAY

ADEPTHOOD = "https://adepthood.example"
ADDRESS = "/workshop/test-goblin/adepthood/mcp"
RESOURCE = "https://connector.example" + ADDRESS
DISCOVERY = "/.well-known/oauth-protected-resource" + ADDRESS
CONFIGURED = {"ADEPTHOOD_ORIGIN": ADEPTHOOD, "ADEPTHOOD_RESOURCE_URL": RESOURCE}
TOKEN = "header.payload-part.signature_part"
BEARER = {"Authorization": "Bearer " + TOKEN}
CHALLENGE = (
    f'Bearer resource_metadata="https://connector.example{DISCOVERY}", '
    'scope="habits:read habits:write offline_access"'
)
LISTING = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
NAMES = ("habits_today", "habit_event_record")
# A tool process that answers every request with what it was started with.
CHILD = (
    "import json, os, sys\n"
    "for line in sys.stdin:\n"
    "    message = json.loads(line)\n"
    "    if 'id' in message:\n"
    "        seen = {'environment': dict(os.environ), 'directory': os.getcwd()}\n"
    "        answer = {'jsonrpc': '2.0', 'id': message['id'], 'result': seen}\n"
    "        print(json.dumps(answer), flush=True)\n"
)
COMMAND = shlex.join([sys.executable, "-I", "-c", CHILD])
VARIABLES = (
    "ADEPTHOOD_ORIGIN",
    "ADEPTHOOD_RESOURCE_URL",
    "ADEPTHOOD_COMMAND",
    "ADEPTHOOD_READ_TOOLS",
    "CREEKMASONS_PRIVATE_ORIGIN",
    "WORKSHOP_STATELESS",
)


def load(**variables):
    """Start gateway.py as a deployment with these extra variables would."""
    spec = importlib.util.spec_from_file_location("adepthood_transport", GATEWAY)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, ENVIRONMENT):
        for name in VARIABLES:
            os.environ.pop(name, None)
        os.environ.update(variables)
        spec.loader.exec_module(module)
    return module


def send(module, method, path, payload=None, headers=None):
    """Give the gateway's handler one HTTP request without opening a port.

    A socket pair works on a host that has no IPv6 loopback to listen on.
    """
    ours, theirs = socket.socketpair()
    try:
        body = json.dumps(payload).encode()
        head = {
            "Content-Type": "application/json",
            "Content-Length": len(body),
            **(headers or {}),
        }
        lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in head.items())]
        ours.sendall("\r\n".join([*lines, "", ""]).encode() + body)
        module.Handler(theirs, ("::1", 0), None)
        response = http.client.HTTPResponse(ours, method=method)
        response.begin()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        ours.close()
        theirs.close()


def session(status=200, body=b'{"scopes": ["habits:read", "habits:write"]}'):
    """Stand in for the connection class of an Adepthood that answers this."""
    connection = MagicMock()
    response = connection.return_value.getresponse.return_value
    response.status = status
    response.read.return_value = body
    return connection


def granting(*scopes):
    return session(body=json.dumps({"scopes": list(scopes)}).encode())


def listed(*arguments):
    """Answer as a tool process that lists both tools would."""
    tools = [{"name": name} for name in NAMES]
    return {"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}}


def calling(tool):
    return LISTING | {"method": "tools/call", "params": {"name": tool}}


class UnconfiguredTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gateway = load()

    def test_the_adepthood_address_is_unknown(self):
        with patch.object(http.client, "HTTPSConnection") as tls:
            for method, path in (("GET", DISCOVERY), ("POST", ADDRESS)):
                with self.subTest(path=path):
                    status, headers, body = send(
                        self.gateway, method, path, LISTING, BEARER
                    )
                    self.assertEqual(status, 404)
                    self.assertNotIn("WWW-Authenticate", headers)
                    self.assertEqual(body, b"")
        tls.assert_not_called()
        self.assertIsNone(self.gateway.ADEPTHOOD)

    def test_the_workshop_address_answers_as_before(self):
        gateway = self.gateway
        status, _, body = send(gateway, "GET", gateway.METADATA)
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {
                "resource": "https://geoffe-gallinger.com/workshop/test-goblin/mcp",
                "authorization_servers": ["https://issuer.example"],
                "scopes_supported": ["test:read", "test:write"],
                "bearer_methods_supported": ["header"],
            },
        )
        status, headers, _ = send(gateway, "POST", gateway.PATH, LISTING)
        self.assertEqual(status, 401)
        self.assertEqual(
            headers["WWW-Authenticate"],
            'Bearer resource_metadata="https://geoffe-gallinger.com'
            '/.well-known/oauth-protected-resource/workshop/test-goblin/mcp", '
            'scope="test:read test:write"',
        )


class ConfigurationTests(unittest.TestCase):
    def test_refuses_to_start_with_one_variable_of_the_two(self):
        for name, value in CONFIGURED.items():
            with self.subTest(only=name), self.assertRaises(RuntimeError):
                load(**{name: value})

    def test_refuses_to_start_with_an_origin_that_is_not_a_bare_https_origin(self):
        for origin in (
            "",
            "adepthood.example",
            "http://adepthood.example",
            "https://adepthood.example/",
            "https://adepthood.example/api",
            "https://adepthood.example?next=1",
            "https://adepthood.example#part",
            "https://user@adepthood.example",
            "https://adepthood.example:port",
            "https://adepthood.example:99999",
            "https://adepthood.example\n",
        ):
            with self.subTest(origin=origin), self.assertRaises(RuntimeError):
                load(**CONFIGURED | {"ADEPTHOOD_ORIGIN": origin})

    def test_refuses_to_start_with_an_address_it_cannot_serve(self):
        for address in (
            "",
            "connector.example/adepthood/mcp",
            "http://connector.example/adepthood/mcp",
            "https://connector.example",
            "https://connector.example/adepthood",
            "https://connector.example/adepthood/mcp/",
            "https://connector.example/adepthoodmcp",
            "https://connector.example/adepthood/mcp?next=1",
            "https://connector.example/adepthood/mcp#part",
            "https://user@connector.example/adepthood/mcp",
            "https://connector.example:99999/adepthood/mcp",
            "https:///adepthood/mcp",
            "https://connector.example//mcp",
            "https://connector.example/adepthood/mcp\n",
            # The Workshop address and its metadata are already taken.
            "https://connector.example/workshop/test-goblin/mcp",
            "https://connector.example/.well-known/oauth-protected-resource"
            "/workshop/test-goblin/mcp",
        ):
            with self.subTest(address=address), self.assertRaises(RuntimeError):
                load(**CONFIGURED | {"ADEPTHOOD_RESOURCE_URL": address})


class AdepthoodResourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gateway = load(**CONFIGURED, ADEPTHOOD_COMMAND=COMMAND)

    def post(self, payload, connection, headers=BEARER, gateway=None):
        with (
            patch.object(http.client, "HTTPSConnection", connection),
            patch.object(http.client, "HTTPConnection") as plain,
        ):
            answer = send(gateway or self.gateway, "POST", ADDRESS, payload, headers)
        plain.assert_not_called()
        return answer

    def test_metadata_names_adepthood_as_the_authorization_server(self):
        for method in ("GET", "HEAD"):
            with self.subTest(method=method):
                status, headers, _ = send(self.gateway, method, DISCOVERY)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(
            json.loads(send(self.gateway, "GET", DISCOVERY)[2]),
            {
                "resource": RESOURCE,
                "authorization_servers": [ADEPTHOOD],
                "scopes_supported": ["habits:read", "habits:write", "offline_access"],
                "bearer_methods_supported": ["header"],
            },
        )
        self.assertEqual(send(self.gateway, "POST", DISCOVERY, LISTING)[0], 404)

    def test_a_request_that_carries_no_usable_token_is_challenged_unasked(self):
        for authorization in (
            None,
            "Basic " + TOKEN,
            "Bearer",
            "Bearer ",
            "Bearer two parts",
            "Bearer " + TOKEN + "=",
            "Bearer " + "t" * 4001,
        ):
            connection = session()
            sent = {"Authorization": authorization} if authorization else {}
            with self.subTest(authorization=authorization):
                status, headers, body = self.post(LISTING, connection, sent)
                self.assertEqual(status, 401)
                self.assertEqual(headers["WWW-Authenticate"], CHALLENGE)
                self.assertEqual(body, b"")
                connection.assert_not_called()

    def test_adepthood_is_asked_about_the_token_over_tls(self):
        connection = session()
        with patch.object(self.gateway, "invoke", side_effect=listed):
            status, _, _ = self.post(LISTING, connection)
        self.assertEqual(status, 200)
        connection.assert_called_once_with("adepthood.example", None, timeout=8)
        connection.return_value.request.assert_called_once_with(
            "GET", "/agents/habits/session", headers=BEARER
        )
        connection.return_value.close.assert_called_once_with()

    def test_a_port_in_the_origin_is_used_and_the_scheme_may_be_any_case(self):
        gateway = load(**CONFIGURED | {"ADEPTHOOD_ORIGIN": ADEPTHOOD + ":8443"})
        connection = session()
        with patch.object(gateway, "invoke", side_effect=listed):
            status, _, _ = self.post(
                LISTING, connection, {"Authorization": "bearer " + TOKEN}, gateway
            )
        self.assertEqual(status, 200)
        connection.assert_called_once_with("adepthood.example", 8443, timeout=8)
        connection.return_value.request.assert_called_once_with(
            "GET", "/agents/habits/session", headers=BEARER
        )

    def test_a_refusal_keeps_its_status_and_an_outage_is_unavailable(self):
        outage = MagicMock(side_effect=OSError("unreachable"))
        dropped = session()
        dropped.return_value.getresponse.side_effect = http.client.BadStatusLine("")
        cases = (
            (session(401), 401),
            (session(403), 403),
            (session(404), 503),
            (session(302), 503),
            (session(500), 503),
            (outage, 503),
            (dropped, 503),
            (session(body=b"<html>"), 503),
            (session(body=b"[]"), 503),
            (session(body=b"{}"), 503),
            (session(body=b'{"scopes": "habits:read"}'), 503),
            (session(body=b'{"scopes": [["habits:read"]]}'), 503),
            (granting(), 403),
            (granting("vault:read", "test:read"), 403),
        )
        with patch.object(self.gateway, "invoke") as invoke:
            for number, (connection, expected) in enumerate(cases):
                with self.subTest(case=number):
                    status, headers, body = self.post(LISTING, connection)
                    self.assertEqual(status, expected)
                    self.assertEqual(body, b"")
                    self.assertEqual(
                        headers.get("WWW-Authenticate"),
                        CHALLENGE if expected == 401 else None,
                    )
        invoke.assert_not_called()

    def test_read_scope_lists_read_tools_and_cannot_call_a_write_tool(self):
        connection = granting("habits:read", "vault:read")
        with patch.object(self.gateway, "invoke", side_effect=listed) as invoke:
            status, _, body = self.post(LISTING, connection)
            self.assertEqual(status, 200)
            self.assertEqual(
                json.loads(body)["result"]["tools"], [{"name": "habits_today"}]
            )
            self.assertEqual(
                self.post(calling("habit_event_record"), connection)[0], 403
            )
            self.assertEqual(invoke.call_count, 1)
            self.assertEqual(self.post(calling("habits_today"), connection)[0], 200)
            self.assertEqual(invoke.call_count, 2)

    def test_write_scope_alone_cannot_read(self):
        connection = granting("habits:write")
        with patch.object(self.gateway, "invoke", side_effect=listed) as invoke:
            _, _, body = self.post(LISTING, connection)
            self.assertEqual(
                json.loads(body)["result"]["tools"], [{"name": "habit_event_record"}]
            )
            self.assertEqual(self.post(calling("habits_today"), connection)[0], 403)
            self.assertEqual(invoke.call_count, 1)
            self.assertEqual(
                self.post(calling("habit_event_record"), connection)[0], 200
            )

    def test_the_read_tools_can_be_named_by_the_deployment(self):
        gateway = load(**CONFIGURED, ADEPTHOOD_READ_TOOLS="first,second")
        self.assertEqual(gateway.ADEPTHOOD.read_tools, {"first", "second"})
        self.assertEqual(self.gateway.ADEPTHOOD.read_tools, {"habits_today"})
        self.assertEqual(
            load(**CONFIGURED).ADEPTHOOD.command,
            ("python", "-I", "-m", "habit_goblin.adepthood_workshop"),
        )

    def test_a_browser_is_accepted_only_from_the_origin_of_this_address(self):
        connection = session()
        with patch.object(self.gateway, "invoke", side_effect=listed):
            for origin, expected in (
                ("https://connector.example", 200),
                ("https://geoffe-gallinger.com", 403),
                (ADEPTHOOD, 403),
            ):
                with self.subTest(origin=origin):
                    headers = BEARER | {"Origin": origin}
                    status, _, _ = self.post(LISTING, connection, headers)
                    self.assertEqual(status, expected)
        self.assertEqual(connection.call_count, 1)

    def test_a_tool_call_runs_in_a_directory_that_does_not_outlive_it(self):
        seen = {}

        async def exchange(directory, message, version, resource, token):
            seen.update(directory=directory, resource=resource, token=token)
            seen.update(existed=directory.is_dir(), kept=list(directory.iterdir()))
            return {"jsonrpc": "2.0", "id": message["id"], "result": version}

        with (
            patch.object(self.gateway, "exchange", exchange),
            patch.object(self.gateway.fcntl, "flock") as lock,
        ):
            status, _, body = self.post(calling("habits_today"), session())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["result"], "2025-03-26")
        self.assertIs(seen["resource"], self.gateway.ADEPTHOOD)
        self.assertEqual(seen["token"], TOKEN)
        self.assertEqual(
            seen["directory"].parent.resolve(), Path(tempfile.gettempdir()).resolve()
        )
        self.assertTrue(seen["existed"])
        self.assertEqual(seen["kept"], [])
        self.assertFalse(seen["directory"].exists())
        lock.assert_not_called()

    def test_the_tool_process_receives_the_token_in_its_environment_only(self):
        launch = asyncio.create_subprocess_exec
        with patch.object(asyncio, "create_subprocess_exec", wraps=launch) as spy:
            status, _, body = self.post(calling("habits_today"), session())
        self.assertEqual(status, 200)
        started = json.loads(body)["result"]
        self.assertEqual(started["environment"]["ADEPTHOOD_ACCESS_TOKEN"], TOKEN)
        self.assertEqual(started["environment"]["ADEPTHOOD_ORIGIN"], ADEPTHOOD)
        self.assertLessEqual(
            set(started["environment"]),
            {
                "PATH",
                "PYTHONPATH",
                "LANG",
                "LC_CTYPE",
                "HOME",
                "WORKSHOP_DATA_DIR",
                "ADEPTHOOD_ORIGIN",
                "ADEPTHOOD_ACCESS_TOKEN",
            },
        )
        self.assertEqual(
            started["environment"]["HOME"], started["environment"]["WORKSHOP_DATA_DIR"]
        )
        self.assertFalse(Path(started["directory"]).exists())
        self.assertFalse(Path(started["directory"]).is_relative_to("/data"))
        arguments, options = spy.call_args
        self.assertEqual(arguments, (sys.executable, "-I", "-c", CHILD))
        self.assertNotIn(TOKEN, " ".join(arguments))
        self.assertEqual(options["cwd"], Path(started["environment"]["HOME"]))

    def test_the_workshop_address_is_unchanged_beside_the_adepthood_one(self):
        gateway = load(**CONFIGURED, WORKSHOP_COMMAND=COMMAND, WORKSHOP_STATELESS="1")
        granted = ("account", {"test:read"})
        with (
            patch.object(gateway, "authorize", return_value=granted) as authorize,
            patch.object(http.client, "HTTPSConnection") as tls,
        ):
            workshop = {"Authorization": "Bearer oat_token"}
            status, _, body = send(
                gateway, "POST", gateway.PATH, calling("read"), workshop
            )
            origin = workshop | {"Origin": "https://connector.example"}
            refused = send(gateway, "POST", gateway.PATH, calling("read"), origin)
            written = send(gateway, "POST", gateway.PATH, calling("write"), workshop)
        self.assertEqual(status, 200)
        environment = json.loads(body)["result"]["environment"]
        self.assertNotIn("ADEPTHOOD_ACCESS_TOKEN", environment)
        self.assertNotIn("ADEPTHOOD_ORIGIN", environment)
        self.assertEqual(refused[0], 403)
        self.assertEqual(written[0], 403)
        authorize.assert_called_with("Bearer oat_token")
        tls.assert_not_called()
        status, headers, _ = send(gateway, "POST", gateway.PATH, LISTING)
        self.assertEqual(status, 401)
        self.assertIn(gateway.METADATA, headers["WWW-Authenticate"])
        self.assertIn('scope="test:read"', headers["WWW-Authenticate"])
