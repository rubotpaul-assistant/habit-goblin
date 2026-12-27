"""Contract for the shared, stateless Workshop MCP transport."""

import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

GATEWAY = Path(__file__).resolve().parents[1] / "gateway.py"
ACCOUNT_SERVICE = "CREEKMASONS_PRIVATE_ORIGIN"
ENVIRONMENT = {
    "WORKSHOP_PRODUCT": "test",
    "WORKSHOP_COMMAND": "unused",
    "WORKSHOP_READ_TOOLS": "read",
    "WORKSHOP_SERVICE_KEY": "x" * 32,
    "CLERK_ISSUER": "https://issuer.example",
}
GRANT = {"account_id": "account", "scopes": ["test:read", "other:read"]}
SENT = ("POST", "/api/internal/pilot/test/authorize")
HEADERS = {
    "Authorization": "Bearer oat_token",
    "X-Creekmasons-Service-Key": "x" * 32,
}


def load(account_service=None):
    """Start gateway.py as a deployment with these variables would."""
    spec = importlib.util.spec_from_file_location("workshop_transport", GATEWAY)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, ENVIRONMENT):
        os.environ.pop(ACCOUNT_SERVICE, None)
        if account_service is not None:
            os.environ[ACCOUNT_SERVICE] = account_service
        spec.loader.exec_module(module)
    return module


def answering(grant):
    """Stand in for a connection class whose service answers with a grant."""
    connection = MagicMock()
    response = connection.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(grant).encode()
    return connection


gateway = load()


class TransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = gateway.Server(("::1", 0), gateway.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, method, path, payload=None):
        conn = http.client.HTTPConnection("::1", self.server.server_port, timeout=5)
        try:
            conn.request(
                method, path, json.dumps(payload), {"Content-Type": "application/json"}
            )
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_discovery_and_challenge(self):
        status, _, body = self.request("GET", gateway.METADATA)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["resource"], gateway.ORIGIN + gateway.PATH)
        status, headers, _ = self.request("POST", gateway.PATH)
        self.assertEqual(status, 401)
        self.assertIn(gateway.METADATA, headers["WWW-Authenticate"])

    def test_read_grant_filters_tools_and_rejects_write_before_dispatch(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        result = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"tools": [{"name": "read"}, {"name": "write"}]},
        }
        with (
            patch.object(gateway, "authorize", return_value=("account", {"test:read"})),
            patch.object(gateway, "invoke", return_value=result) as invoke,
        ):
            status, _, body = self.request("POST", gateway.PATH, request)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["result"]["tools"], [{"name": "read"}])
            request.update(method="tools/call", params={"name": "write"})
            self.assertEqual(self.request("POST", gateway.PATH, request)[0], 403)
            self.assertEqual(invoke.call_count, 1)

    def test_a_reader_can_open_the_dashboard_page_and_no_other(self):
        page, other = {"uri": gateway.PAGE}, {"uri": "file:///data/other"}
        listed = {"jsonrpc": "2.0", "id": 1, "result": {"resources": [page, other]}}
        request = {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}
        with (
            patch.object(gateway, "authorize", return_value=("account", {"test:read"})),
            patch.object(gateway, "invoke", return_value=listed) as invoke,
        ):
            _, _, body = self.request("POST", gateway.PATH, request)
            self.assertEqual(json.loads(body)["result"]["resources"], [page])
            request["method"] = "resources/read"
            for params in (other, {}, None):
                with self.subTest(params=params):
                    _, _, body = self.request(
                        "POST", gateway.PATH, {**request, "params": params}
                    )
                    self.assertEqual(json.loads(body)["error"]["code"], -32002)
            self.assertEqual(invoke.call_count, 1)
            self.request("POST", gateway.PATH, {**request, "params": page})
            self.assertEqual(invoke.call_args.args[0]["params"], page)

    def test_the_page_needs_the_read_scope(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}
        with (
            patch.object(
                gateway, "authorize", return_value=("account", {"test:write"})
            ),
            patch.object(gateway, "invoke") as invoke,
        ):
            self.assertEqual(self.request("POST", gateway.PATH, request)[0], 403)
            invoke.assert_not_called()

    def test_the_handshake_offers_tools_and_the_page(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        result = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"capabilities": {"logging": {}}},
        }
        with (
            patch.object(gateway, "authorize", return_value=("account", {"test:read"})),
            patch.object(gateway, "invoke", return_value=result),
        ):
            _, _, body = self.request("POST", gateway.PATH, request)
            offered = json.loads(body)["result"]["capabilities"]
            self.assertEqual(offered, {"tools": {}, "resources": {}})


class PageBesideToolTests(unittest.TestCase):
    """A chat may fetch the page while the same account's tool call still runs."""

    def invoke(self, method, data):
        seen = []

        async def exchange(directory, message, version):
            seen.append(directory)
            return {"jsonrpc": "2.0", "id": message["id"], "result": {}}

        message = {"jsonrpc": "2.0", "id": 1, "method": method}
        with (
            patch.object(gateway, "exchange", exchange),
            patch.object(gateway, "DATA", data),
        ):
            gateway.invoke(message, "account", "2025-06-18")
        return seen[0]

    def test_the_page_neither_waits_for_the_account_nor_opens_its_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            (data / "account").mkdir()
            with (data / "account" / ".request.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                for method in ("resources/list", "resources/read"):
                    self.assertNotIn(data, self.invoke(method, data).parents)
                with self.assertRaises(gateway.RequestError) as refused:
                    self.invoke("tools/call", data)
                self.assertEqual(refused.exception.status, 429)
            self.assertEqual(self.invoke("tools/call", data), data / "account")


class AccountServiceTests(unittest.TestCase):
    def authorize(self, module, tls, plain):
        with (
            patch.object(http.client, "HTTPSConnection", tls),
            patch.object(http.client, "HTTPConnection", plain),
        ):
            return module.authorize("Bearer oat_token")

    def test_default_is_the_private_service_in_the_same_environment(self):
        tls, plain = MagicMock(), answering(GRANT)
        account, scopes = self.authorize(load(), tls, plain)
        plain.assert_called_once_with(
            "creekmasons-auth.railway.internal", 8080, timeout=8
        )
        tls.assert_not_called()
        plain.return_value.request.assert_called_once_with(
            *SENT, body=b"", headers=HEADERS
        )
        self.assertEqual(account, hashlib.sha256(b"account").hexdigest())
        self.assertEqual(scopes, {"test:read"})

    def test_a_public_service_is_called_over_tls(self):
        tls, plain = answering(GRANT), MagicMock()
        account, scopes = self.authorize(load("https://auth.example"), tls, plain)
        tls.assert_called_once_with("auth.example", None, timeout=8)
        plain.assert_not_called()
        tls.return_value.request.assert_called_once_with(
            *SENT, body=b"", headers=HEADERS
        )
        self.assertEqual(account, hashlib.sha256(b"account").hexdigest())
        self.assertEqual(scopes, {"test:read"})

    def test_a_port_in_the_address_is_used(self):
        tls, plain = answering(GRANT), MagicMock()
        self.authorize(load("https://auth.example:18443"), tls, plain)
        tls.assert_called_once_with("auth.example", 18443, timeout=8)
        tls, plain = MagicMock(), answering(GRANT)
        self.authorize(load("http://other.railway.internal:3000"), tls, plain)
        plain.assert_called_once_with("other.railway.internal", 3000, timeout=8)

    def test_refuses_to_start_with_an_address_that_could_expose_the_key(self):
        for address in (
            "",
            "auth.example",
            "http://auth.example",
            "http://railway.internal.example",
            "http://auth.railway.internal.example",
            "ftp://auth.example",
            "https://auth.example/",
            "https://auth.example/path",
            "https://auth.example?next=1",
            "https://auth.example#part",
            "https://user:password@auth.example",
            "https://auth.example:port",
            "https://auth.example\n",
        ):
            with self.subTest(address=address), self.assertRaises(RuntimeError):
                load(address)

    def test_refuses_to_start_with_a_port_that_cannot_exist(self):
        with self.assertRaises(ValueError):
            load("https://auth.example:99999")
