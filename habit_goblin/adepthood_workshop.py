"""Private stdio transport launched for one request an Adepthood token allows."""

from __future__ import annotations

import os
import re

import httpx2

from habit_goblin.adepthood import AdepthoodHabitsClient, register_adepthood_tools
from habit_goblin.mcp import HabitMCPServer

_HTTPS_ORIGIN = re.compile(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?")
_TIMEOUT_SECONDS = 10.0


def main() -> None:
    """Serve the Adepthood tools with the token the gateway put in the environment.

    The process opens no database and writes no file. The token leaves the
    environment before any tool runs, so nothing started later inherits it.
    """
    origin = os.environ.get("ADEPTHOOD_ORIGIN", "")
    token = os.environ.pop("ADEPTHOOD_ACCESS_TOKEN", "")
    if not _HTTPS_ORIGIN.fullmatch(origin) or not token:
        raise ValueError("Adepthood mode needs an https origin and an access token")
    with httpx2.Client(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as http:
        server = HabitMCPServer(name="habit-goblin-adepthood", version="0.1.0")
        register_adepthood_tools(server, AdepthoodHabitsClient(origin, token, http))
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
