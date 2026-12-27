"""Private stdio transport launched for one verified Workshop subject."""

from __future__ import annotations

import os
from pathlib import Path

from habit_goblin.identity import DESCRIPTION, ICONS, INSTRUCTIONS, WEBSITE_URL
from habit_goblin.mcp import HabitMCPServer, register_tools
from habit_goblin.repository import SqliteHabitRepository
from habit_goblin.service import HabitService


def main() -> None:
    """Use the persistent directory selected by the authenticating gateway."""
    data_dir = Path(os.environ["WORKSHOP_DATA_DIR"])
    if not data_dir.is_absolute() or not data_dir.is_dir():
        raise ValueError("WORKSHOP_DATA_DIR must be an existing absolute directory")
    with SqliteHabitRepository(data_dir / "habit.sqlite3") as repository:
        server = HabitMCPServer(
            name="habit-goblin",
            title="Habit Goblin",
            description=DESCRIPTION,
            instructions=INSTRUCTIONS,
            website_url=WEBSITE_URL,
            icons=ICONS,
            version="0.1.0",
        )
        register_tools(server, HabitService(repository), lambda: data_dir.name)
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
