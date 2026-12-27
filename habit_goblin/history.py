"""The Habit history: a year of completions, drawn as days on the dashboard page."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from habit_goblin.domain import EventKind, HabitState

if TYPE_CHECKING:
    from habit_goblin.domain import Habit
    from habit_goblin.service import HabitService

# Only the page calls this tool, so chat apps keep it from the assistant.
HISTORY_META = {"ui": {"visibility": ["app"]}}
HISTORY_DESCRIPTION = (
    "Return the last 365 days of completions for each habit that isn't archived. The "
    "dashboard page calls this when its history opens."
)
LINE = "History for the dashboard page."
_SPAN = timedelta(days=365)
_GLYPHS = ("shoe", "mat", "book")


def history(service: HabitService, owner_id: str, now: datetime) -> dict[str, Any]:
    """Return what the page draws for one owner's habits, in their listed order."""
    habits = [
        habit
        for habit in service.list_habits(owner_id=owner_id)
        if habit.state is not HabitState.ARCHIVED
    ]
    return {
        "version": 1,
        "goblin": "habit",
        "kind": "days",
        "series": [
            {
                "id": f"habit-{index + 1}",
                "name": " ".join(habit.name.split()),
                "glyph": _GLYPHS[index % len(_GLYPHS)],
                "done": _completions(service, habit, now),
            }
            for index, habit in enumerate(habits)
        ],
    }


def _completions(service: HabitService, habit: Habit, now: datetime) -> list[str]:
    """List when a habit was completed, oldest first."""
    return [
        _instant(event.occurred_at)
        for event in service.list_events(owner_id=habit.owner_id, habit_id=habit.id)
        if event.kind is EventKind.COMPLETION and now - _SPAN < event.occurred_at <= now
    ]


def _instant(moment: datetime) -> str:
    """Write a moment in UTC, for the page to turn into the viewer's day."""
    return f"{moment.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
