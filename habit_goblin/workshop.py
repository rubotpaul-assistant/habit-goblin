"""Private stdio transport launched for one verified Workshop subject."""

from __future__ import annotations

import os
from pathlib import Path

from habit_goblin.adepthood import AdepthoodClient, open_http
from habit_goblin.identity import DESCRIPTION, ICONS, INSTRUCTIONS, WEBSITE_URL
from habit_goblin.linked import Link, LinkedHabitServer
from habit_goblin.mcp import register_tools
from habit_goblin.repository import SqliteHabitRepository
from habit_goblin.service import HabitService

# Its presence says that Adepthood answered this person's last call. It is empty.
MARKER = ".uses-adepthood"


def main() -> None:
    """Use the persistent directory selected by the authenticating gateway."""
    # The note goes first, before anything could read or pass on the environment.
    note = os.environ.pop("WORKSHOP_ASSERTION", None)
    origin = os.environ.pop("ADEPTHOOD_ORIGIN", None)
    data_dir = Path(os.environ["WORKSHOP_DATA_DIR"])
    if not data_dir.is_absolute() or not data_dir.is_dir():
        raise ValueError("WORKSHOP_DATA_DIR must be an existing absolute directory")
    with SqliteHabitRepository(data_dir / "habit.sqlite3") as repository:
        server = LinkedHabitServer(
            name="habit-goblin",
            title="Habit Goblin",
            description=DESCRIPTION,
            instructions=INSTRUCTIONS,
            website_url=WEBSITE_URL,
            icons=ICONS,
            version="0.1.0",
        )

        def owner() -> str:
            return data_dir.name

        register_tools(server, HabitService(repository), owner)
        if origin:
            client = AdepthoodClient(open_http(origin, note)) if note else None
            server.follow(Link(client, data_dir / MARKER, owner))
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
