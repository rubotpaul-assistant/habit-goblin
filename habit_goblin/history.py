"""The Habit history: a year of completions, drawn as days on the dashboard page."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import date

    from habit_goblin.service import HabitService

# Only the page calls this tool, so chat apps keep it from the assistant.
HISTORY_META = {"ui": {"visibility": ["app"]}}
HISTORY_DESCRIPTION = (
    "Return the last 365 days of completions for each habit that isn't archived. The "
    "dashboard page calls this when its history opens."
)
LINE = "History for the dashboard page."
_GLYPHS = ("shoe", "mat", "book")


def history(service: HabitService, owner_id: str, now: datetime) -> dict[str, Any]:
    """Return what the page draws for one owner's habits, in their listed order."""
    habits = service.completion_history(owner_id=owner_id, now=now)
    return {
        "version": 1,
        "goblin": "habit",
        "kind": "days",
        "series": [
            {
                "id": f"habit-{index + 1}",
                "name": " ".join(habit.name.split()),
                "glyph": _GLYPHS[index % len(_GLYPHS)],
                "done": [_written(done) for done in habit.done],
            }
            for index, habit in enumerate(habits)
        ],
    }


def _written(done: date) -> str:
    """Write a moment in UTC, for the page to turn into the viewer's day.

    A plain date stays one: the page draws it on that day for every viewer.
    """
    if isinstance(done, datetime):
        return f"{done.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
    return done.isoformat()
