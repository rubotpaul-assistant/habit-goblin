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
from typing import NamedTuple
from urllib.parse import urlsplit

PRODUCT = os.environ["WORKSHOP_PRODUCT"]
ORIGIN = "https://geoffe-gallinger.com"
PATH = f"/workshop/{PRODUCT}-goblin/mcp"
METADATA = "/.well-known/oauth-protected-resource" + PATH
STATELESS = os.getenv("WORKSHOP_STATELESS") == "1"
SCOPES = [PRODUCT + ":read"] if STATELESS else [PRODUCT + ":read", PRODUCT + ":write"]
READ_TOOLS = frozenset(os.environ["WORKSHOP_READ_TOOLS"].split(","))
COMMAND = shlex.split(os.environ["WORKSHOP_COMMAND"])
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
MAX_INPUT = 256 * 1024
CAPACITY = threading.BoundedSemaphore(12)
VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


class Resource(NamedTuple):
    """One protected MCP address: who signs people in and what it may run."""

    path: str
    metadata: str
    origin: str
    issuer: str
    product: str
    scopes: tuple
    read_tools: frozenset
    command: tuple
    stateless: bool
    # What an assistant is told to ask for when it signs a person in. This can
    # name more than the tools check: staying signed in is not a tool scope.
    asks: tuple

    def needs(self, tool):
        return self.product + (":read" if tool in self.read_tools else ":write")


def adepthood(origin, address):
    """Describe the address where people sign in with an Adepthood account."""
    bare = r"https://[a-zA-Z0-9.-]+(?::([0-9]{1,5}))?"
    issuer = re.fullmatch(bare, origin or "")
    # A path segment starts with a letter or a digit, so this address cannot
    # be the metadata address of the Workshop one.
    served = re.fullmatch(
        f"({bare})((?:/[a-zA-Z0-9][a-zA-Z0-9._~-]*)*/mcp)", address or ""
    )
    if (
        not issuer
        or not served
        or served[3] == PATH
        or any(int(port or 0) > 65535 for port in (issuer[1], served[2]))
    ):
        raise RuntimeError("Adepthood resource configuration is missing or malformed")
    tools = os.getenv("ADEPTHOOD_READ_TOOLS", "habits_today")
    run = os.getenv("ADEPTHOOD_COMMAND", "python -I -m habit_goblin.adepthood_workshop")
    return Resource(
        path=served[3],
        metadata="/.well-known/oauth-protected-resource" + served[3],
        origin=served[1],
        issuer=origin,
        product="habits",
        scopes=("habits:read", "habits:write"),
        read_tools=frozenset(tools.split(",")),
        command=tuple(shlex.split(run)),
        stateless=True,
        # Without offline_access Adepthood issues no refresh token, and the
        # person would sign in again every ten minutes.
        asks=("habits:read", "habits:write", "offline_access"),
    )


WORKSHOP = Resource(
    PATH,
    METADATA,
    ORIGIN,
    ISSUER,
    PRODUCT,
    tuple(SCOPES),
    READ_TOOLS,
    tuple(COMMAND),
    STATELESS,
    tuple(SCOPES),
)
# Adepthood mode is a second address that is served only when both variables
# are set. Adepthood signs people in there and holds their habits; this
# service cannot read their tokens and stores nothing for them.
ADEPTHOOD = None
if "ADEPTHOOD_ORIGIN" in os.environ or "ADEPTHOOD_RESOURCE_URL" in os.environ:
    ADEPTHOOD = adepthood(
        os.getenv("ADEPTHOOD_ORIGIN"), os.getenv("ADEPTHOOD_RESOURCE_URL")
    )
RESOURCES = {resource.path: resource for resource in (WORKSHOP, ADEPTHOOD) if resource}
DESCRIBED = {resource.metadata: resource for resource in RESOURCES.values()}


class RequestError(Exception):
    def __init__(self, status):
        self.status = status


def authorize(bearer):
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
        return hashlib.sha256(subject.encode()).hexdigest(), set(
            grant["scopes"]
        ).intersection(SCOPES)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        raise RequestError(503) from None
    finally:
        client.close()


def authorize_adepthood(bearer):
    found = re.fullmatch(r"(?i:Bearer) ([A-Za-z0-9._-]{1,4000})", bearer)
    if not found:
        raise RequestError(401)
    # Only Adepthood can read its tokens, so it is asked about each one.
    address = urlsplit(ADEPTHOOD.issuer)
    client = http.client.HTTPSConnection(address.hostname, address.port, timeout=8)
    try:
        client.request(
            "GET",
            "/agents/habits/session",
            headers={"Authorization": "Bearer " + found[1]},
        )
        response = client.getresponse()
        if response.status != 200:
            raise RequestError(
                response.status if response.status in (401, 403) else 503
            )
        scopes = json.loads(response.read(16384))["scopes"]
        if not isinstance(scopes, list):
            raise ValueError("invalid session")
        return found[1], set(scopes).intersection(ADEPTHOOD.scopes)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        raise RequestError(503) from None
    finally:
        client.close()


def admit(resource, bearer):
    """Return the account directory, the scopes and any token the tools need."""
    if resource is ADEPTHOOD:
        token, scopes = authorize_adepthood(bearer)
        return None, scopes, token
    return *authorize(bearer), None


async def exchange(directory, message, version, resource=WORKSHOP, token=None):
    # The tool process needs the account directory and runtime paths only.
    env = {
        name: os.environ[name]
        for name in ("PATH", "PYTHONPATH", "LANG")
        if name in os.environ
    }
    env.update(HOME=str(directory), WORKSHOP_DATA_DIR=str(directory))
    if token:
        # The environment is the one place the token is handed over: it is
        # not in the command line, in a file or in a log.
        env.update(ADEPTHOOD_ORIGIN=resource.issuer, ADEPTHOOD_ACCESS_TOKEN=token)
    child = await asyncio.create_subprocess_exec(
        *resource.command,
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


def invoke(message, subject, version, resource=WORKSHOP, token=None):
    with contextlib.ExitStack() as stack:
        if resource.stateless:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        else:
            directory = Path("/data") / subject
            directory.mkdir(mode=0o700, exist_ok=True)
            lock = stack.enter_context((directory / ".request.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RequestError(429) from None
        try:
            return asyncio.run(
                asyncio.wait_for(
                    exchange(directory, message, version, resource, token), 20
                )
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
        if path in DESCRIBED and self.command in ("HEAD", "GET"):
            resource = DESCRIBED[path]
            return self.reply(
                200,
                {
                    "resource": resource.origin + resource.path,
                    "authorization_servers": [resource.issuer],
                    "scopes_supported": resource.asks,
                    "bearer_methods_supported": ["header"],
                },
            )
        if path not in RESOURCES:
            raise RequestError(404)
        resource = RESOURCES[path]
        if self.headers.get("Origin", resource.origin) != resource.origin:
            raise RequestError(403)
        subject, scopes, token = admit(resource, self.headers.get("Authorization", ""))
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
        if method not in ("initialize", "tools/list", "tools/call"):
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
            if resource.needs(params["name"]) not in scopes:
                raise RequestError(403)
        result = invoke(message, subject, version, resource, token)
        if method == "initialize" and "result" in result:
            result["result"]["capabilities"] = {"tools": {}}
        if method == "tools/list" and "result" in result:
            listed = result["result"]["tools"]
            result["result"]["tools"] = [
                t for t in listed if resource.needs(t["name"]) in scopes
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
                resource = RESOURCES.get(self.path.partition("?")[0], WORKSHOP)
                headers["WWW-Authenticate"] = (
                    f'Bearer resource_metadata="{resource.origin}{resource.metadata}", '
                    f'scope="{" ".join(resource.asks)}"'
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
