"""Contract for the shared, stateless Workshop MCP transport."""

import http.client
import importlib.util
import json
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

GATEWAY = Path(__file__).resolve().parents[1] / "gateway.py"
spec = importlib.util.spec_from_file_location("workshop_transport", GATEWAY)
gateway = importlib.util.module_from_spec(spec)
with patch.dict(
    os.environ,
    {
        "WORKSHOP_PRODUCT": "test",
        "WORKSHOP_COMMAND": "unused",
        "WORKSHOP_READ_TOOLS": "read",
        "WORKSHOP_SERVICE_KEY": "x" * 32,
        "CLERK_ISSUER": "https://issuer.example",
    },
):
    spec.loader.exec_module(gateway)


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
