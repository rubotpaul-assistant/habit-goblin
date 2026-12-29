"""Streamable HTTP transport for an isolated Workshop stdio server."""

import asyncio
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import shlex
import socket
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

PRODUCT = os.environ["WORKSHOP_PRODUCT"]
ORIGIN = "https://geoffe-gallinger.com"
PATH = f"/workshop/{PRODUCT}-goblin/mcp"
METADATA = "/.well-known/oauth-protected-resource" + PATH
STATELESS = os.getenv("WORKSHOP_STATELESS") == "1"
SCOPES = [PRODUCT + ":read"] if STATELESS else [PRODUCT + ":read", PRODUCT + ":write"]
READ_TOOLS = frozenset(os.environ["WORKSHOP_READ_TOOLS"].split(","))
COMMAND = shlex.split(os.environ["WORKSHOP_COMMAND"])
DATA = Path("/data")
ISSUER = os.environ["CLERK_ISSUER"]
KEY = os.environ["WORKSHOP_SERVICE_KEY"]
# The account service that checks every token. The token and the service key
# travel on this connection, so plain HTTP is accepted only for a service on
# Railway's private network; any other address must be HTTPS.
ACCOUNT_SERVICE = os.getenv(
    "CREEKMASONS_PRIVATE_ORIGIN", "http://creekmasons-auth.railway.internal:8080"
)
if (
    len(KEY) < 32
    or not re.fullmatch(r"https://[a-zA-Z0-9.-]+", ISSUER)
    or not re.fullmatch(
        r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?"
        r"|http://[a-zA-Z0-9-]+\.railway\.internal(:[0-9]{1,5})?",
        ACCOUNT_SERVICE,
    )
):
    raise RuntimeError("Workshop service authentication configuration is missing")
ACCOUNT = urlsplit(ACCOUNT_SERVICE)
ACCOUNT_PORT = ACCOUNT.port  # Reading it here refuses a port that cannot exist.
# Where a linked person's Adepthood habits are. Unset, nothing here knows Adepthood.
ADEPTHOOD = os.getenv("ADEPTHOOD_ORIGIN")
if ADEPTHOOD is not None and not re.fullmatch(
    r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?", ADEPTHOOD
):
    raise RuntimeError("ADEPTHOOD_ORIGIN must be an HTTPS origin with no path")
ADEPTHOOD_PORT = urlsplit(ADEPTHOOD or "").port  # The same check as above.
MAX_INPUT = 256 * 1024
CAPACITY = threading.BoundedSemaphore(12)
# The one page this server offers a chat to draw (MCP Apps). It holds no account
# data, but reading it still takes a grant, like everything else here.
PAGE = f"ui://{PRODUCT}-goblin/dashboard.html"
METHODS = frozenset(
    ("initialize", "tools/list", "tools/call", "resources/list", "resources/read")
)
VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


class RequestError(Exception):
    def __init__(self, status):
        self.status = status


def signed_note(grant):
    """Take the account service's one-minute note for Adepthood, if it sent one."""
    note = grant.get("assertion")
    if ADEPTHOOD is None or not isinstance(note, str) or len(note) > 4096:
        return ()
    return (note,) if re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", note, re.A) else ()


def authorize(bearer):
    """Return the account's folder name and scopes, then its note if there is one."""
    if not re.fullmatch(r"Bearer oat_[^\s]{1,4000}", bearer, re.I):
        raise RequestError(401)
    connect = (
        http.client.HTTPSConnection
        if ACCOUNT.scheme == "https"
        else http.client.HTTPConnection
    )
    client = connect(ACCOUNT.hostname, ACCOUNT_PORT, timeout=8)
    try:
        client.request(
            "POST",
            f"/api/internal/pilot/{PRODUCT}/authorize",
            body=b"",
            headers={"Authorization": bearer, "X-Creekmasons-Service-Key": KEY},
        )
        response = client.getresponse()
        if response.status != 200:
            raise RequestError(
                response.status if response.status in (401, 403) else 503
            )
        grant = json.loads(response.read(16384))
        subject = grant["account_id"]
        if (
            not isinstance(subject, str)
            or not subject
            or not isinstance(grant["scopes"], list)
        ):
            raise ValueError("invalid grant")
        return (
            hashlib.sha256(subject.encode()).hexdigest(),
            set(grant["scopes"]).intersection(SCOPES),
            *signed_note(grant),
        )
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        raise RequestError(503) from None
    finally:
        client.close()


async def exchange(directory, message, version, note=None):
    # The tool process needs the account directory and runtime paths only. For a tool
    # call it may also get the note, which names one person, for one minute, for habits.
    env = {
        name: os.environ[name]
        for name in ("PATH", "PYTHONPATH", "LANG")
        if name in os.environ
    }
    env.update(HOME=str(directory), WORKSHOP_DATA_DIR=str(directory))
    if ADEPTHOOD is not None and message["method"] == "tools/call":
        # Without a note the process can still tell that one is missing.
        env.update(ADEPTHOOD_ORIGIN=ADEPTHOOD)
        env.update({} if note is None else {"WORKSHOP_ASSERTION": note})
    child = await asyncio.create_subprocess_exec(
        *COMMAND,
        cwd=directory,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        limit=4 * 1024 * 1024,
    )

    async def send(obj):
        child.stdin.write(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
        await child.stdin.drain()

    async def receive(request_id):
        while line := await child.stdout.readline():
            answer = json.loads(line)
            if answer.get("id") == request_id and (
                "result" in answer or "error" in answer
            ):
                return answer
        raise ValueError("no tool response")

    try:
        if message["method"] != "initialize":
            await send(
                {
                    "jsonrpc": "2.0",
                    "id": "_init",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": version,
                        "capabilities": {},
                        "clientInfo": {"name": "workshop", "version": "1"},
                    },
                }
            )
            if "error" in await receive("_init"):
                raise ValueError("initialization failed")
            await send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await send(message)
        return await receive(message["id"])
    finally:
        if child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                child.kill()
        await child.communicate()


def invoke(message, subject, version, *note):
    with contextlib.ExitStack() as stack:
        # The dashboard page is the same for everyone, so reading it needs no
        # account folder and never collides with a tool call that is still running.
        if STATELESS or message["method"].startswith("resources/"):
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        else:
            directory = DATA / subject
            directory.mkdir(mode=0o700, exist_ok=True)
            lock = stack.enter_context((directory / ".request.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RequestError(429) from None
        try:
            return asyncio.run(
                asyncio.wait_for(exchange(directory, message, version, *note), 20)
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
            RuntimeError,
            EOFError,
        ) as error:
            raise RequestError(503) from error


def names_other_page(message):
    """Say whether a read asks for anything but the dashboard page."""
    params = message.get("params")
    return message["method"] == "resources/read" and (
        not isinstance(params, dict) or params.get("uri") != PAGE
    )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Request lines and tool payloads can contain private information.
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def reply(self, status, obj=None, **headers):
        body = (
            json.dumps(obj, separators=(",", ":")).encode() if obj is not None else b""
        )
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if body:
            self.send_header("Content-Type", "application/json")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def read_payload(self):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415)
        encoding = self.headers.get("Transfer-Encoding")
        if encoding:
            if encoding.lower() != "chunked" or "Content-Length" in self.headers:
                raise RequestError(400)
            data = bytearray()
            while True:
                line = self.rfile.readline(128)
                if not re.fullmatch(rb"[0-9a-fA-F]{1,16}\r\n", line):
                    raise RequestError(400)
                size = int(line, 16)
                if size + len(data) > MAX_INPUT:
                    raise RequestError(413)
                data.extend(self.rfile.read(size))
                if self.rfile.read(2) != b"\r\n":
                    raise RequestError(400)
                if size == 0:
                    break
        else:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_INPUT:
                raise RequestError(413 if length > MAX_INPUT else 400)
            data = self.rfile.read(length)
        return json.loads(data)

    def dispatch(self):
        path = self.path.partition("?")[0]
        if path == "/healthz" and self.command in ("HEAD", "GET"):
            return self.reply(200, {"ok": True})
        if path == METADATA and self.command in ("HEAD", "GET"):
            return self.reply(
                200,
                {
                    "resource": ORIGIN + PATH,
                    "authorization_servers": [ISSUER],
                    "scopes_supported": SCOPES,
                    "bearer_methods_supported": ["header"],
                },
            )
        if path != PATH:
            raise RequestError(404)
        if self.headers.get("Origin", ORIGIN) != ORIGIN:
            raise RequestError(403)
        subject, scopes, *note = authorize(self.headers.get("Authorization", ""))
        if not scopes:
            raise RequestError(403)
        if self.command != "POST":
            return self.reply(405, Allow="POST")
        version = self.headers.get("MCP-Protocol-Version", "2025-03-26")
        if version not in VERSIONS:
            raise RequestError(400)
        message = self.read_payload()
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise RequestError(400)
        method = message.get("method")
        if not isinstance(method, str):
            raise RequestError(400)
        if "id" not in message and method.startswith("notifications/"):
            return self.reply(202)
        rid = message.get("id")
        if type(rid) not in (int, str):
            raise RequestError(400)
        if method == "ping":
            return self.reply(200, {"jsonrpc": "2.0", "id": rid, "result": {}})
        if method not in METHODS:
            return self.reply(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": "Method not found"},
                },
            )
        if method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                raise RequestError(400)
            required = PRODUCT + (":read" if params["name"] in READ_TOOLS else ":write")
            if required not in scopes:
                raise RequestError(403)
        if method.startswith("resources/"):
            if PRODUCT + ":read" not in scopes:
                raise RequestError(403)
            if names_other_page(message):
                error = {"code": -32002, "message": "Resource not found"}
                return self.reply(
                    200, {"jsonrpc": "2.0", "id": message["id"], "error": error}
                )
        result = invoke(message, subject, version, *note)
        if method == "initialize" and "result" in result:
            result["result"]["capabilities"] = {"tools": {}, "resources": {}}
        if method == "resources/list" and "result" in result:
            listed = result["result"]["resources"]
            result["result"]["resources"] = [r for r in listed if r["uri"] == PAGE]
        if method == "tools/list" and "result" in result:
            listed = result["result"]["tools"]
            result["result"]["tools"] = [
                t
                for t in listed
                if PRODUCT + (":read" if t["name"] in READ_TOOLS else ":write")
                in scopes
            ]
        return self.reply(200, result)

    def handle_request(self):
        if not CAPACITY.acquire(blocking=False):
            return self.reply(429, **{"Retry-After": "1"})
        try:
            self.dispatch()
        except RequestError as error:
            headers = {}
            if error.status == 401:
                headers["WWW-Authenticate"] = (
                    f'Bearer resource_metadata="{ORIGIN}{METADATA}", '
                    f'scope="{" ".join(SCOPES)}"'
                )
            self.reply(error.status, **headers)
        except (ValueError, RecursionError):
            self.reply(400)
        except (OSError, EOFError, RuntimeError, TypeError, KeyError):
            self.reply(503)
        finally:
            CAPACITY.release()


for verb in ("GET", "POST", "DELETE", "HEAD"):
    setattr(Handler, f"do_{verb}", Handler.handle_request)


class Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


if __name__ == "__main__":
    os.umask(0o077)
    Server(("::", int(os.getenv("PORT", "8080"))), Handler).serve_forever()
