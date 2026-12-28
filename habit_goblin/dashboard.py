"""The Habit dashboard: today's habits, drawn as a card in the chat.

goblin-dashboard.html is an exact copy of the page built in workshop-dashboard/
in Geoffe-Ga/geoffe-gallinger. Change it there, then copy it here.
"""

from __future__ import annotations

from collections import Counter
from importlib.resources import files
from typing import TYPE_CHECKING, Any

from habit_goblin.domain import EventKind

if TYPE_CHECKING:
    from habit_goblin.domain import HabitDueEvaluation, TodayEvaluation
    from habit_goblin.service import HabitService

PAGE_URI = "ui://habit-goblin/dashboard.html"
PAGE_TYPE = "text/html;profile=mcp-app"
PAGE_META = {"ui": {"prefersBorder": False}}
TOOL_META = {"ui": {"resourceUri": PAGE_URI}}
LINK = "https://geoffe-gallinger.com/workshop/habit-goblin/dashboard/"
DESCRIPTION = (
    "Show the Habit dashboard: which habits are due today and which are done. Call "
    "this when the person asks to see, open, check on or link it, or asks what's due "
    "today. You may also offer it once in a conversation, in one short sentence, "
    "after a habit is checked off. Wait for a yes, and drop it after a no. Nothing is "
    "overdue, and a blank day isn't a miss. If the chat can't draw the card, give the "
    "one-line summary and the link from the result. When the card shows, don't repeat "
    "it in words. Always pass the person's time zone when you know it."
)
TIMEZONE_DESCRIPTION = (
    "The person's IANA time zone, if you know it. Left out, today follows the time "
    "zone of their reminders, or UTC when they have none."
)
_GLYPHS = ("shoe", "mat", "book")
_DONE, _PARTLY, _RESTING, _OPEN = "Done", "Partly", "Resting", "Open"
_LONGEST_LABEL = 22
_LONGEST_IN_LINE = 20
_NAMED_IN_SUMMARY = 3


def page_html() -> str:
    """Read the bundled page."""
    return files("habit_goblin").joinpath("goblin-dashboard.html").read_text("utf-8")


def default_timezone(service: HabitService, owner_id: str) -> str:
    """Return the zone most of the owner's reminders use, or UTC without any."""
    zones = Counter(
        reminder.timezone
        for habit in service.list_habits(owner_id=owner_id)
        for reminder in service.list_reminders(owner_id=owner_id, habit_id=habit.id)
    )
    return zones.most_common(1)[0][0] if zones else "UTC"


def dashboard(evaluation: TodayEvaluation) -> dict[str, Any]:
    """Return what the page draws for one evaluated day."""
    unfinished, done, resting = _sorted_habits(evaluation)
    main = None
    line = "Resting today" if resting else "Nothing due today"
    if unfinished or done:
        total = len(unfinished) + len(done)
        main = {"value": f"{len(done)} of {total}", "label": "done today"}
        line = "All done for today"
    action = {"label": "See my habits", "say": "Show me my habits."}
    if unfinished:
        line = f"{_short(unfinished[0][0], _LONGEST_IN_LINE)}, whenever you like"
        action = {"label": "Check one off", "say": "I'd like to check off a habit."}
    shown = [*unfinished, *done, *resting] if main else []
    return {
        "version": 1,
        "goblin": "habit",
        "empty": main is None,
        "main": main,
        "line": line,
        "bubbles": [
            {"glyph": glyph, "value": value, "label": _short(name, _LONGEST_LABEL)}
            for glyph, (name, value) in zip(_GLYPHS, shown, strict=False)
        ],
        "action": action,
        "link": LINK,
    }


def summary(evaluation: TodayEvaluation) -> str:
    """Say the same in one line, for a chat that can't draw the card."""
    data = dashboard(evaluation)
    main = data["main"]
    sentence = f"{main['value']} {main['label']}" if main else data["line"]
    sentence += f" ({evaluation.local_date:%b} {evaluation.local_date.day})"
    unfinished, _, _ = _sorted_habits(evaluation)
    if unfinished:
        names = [_short(name, _LONGEST_LABEL) for name, _ in unfinished]
        listed = ", ".join(names[:_NAMED_IN_SUMMARY])
        more = len(names) - _NAMED_IN_SUMMARY
        sentence += f". Open: {listed}" + (f" and {more} more" if more > 0 else "")
    return f"{sentence}. Dashboard: {LINK}"


def _sorted_habits(
    evaluation: TodayEvaluation,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    """Split today's habits into unfinished, done and resting, in their given order.

    Unfinished ones with nothing recorded today come first, so the card never leads
    with one the person already decided about.

    A completion counts even on a day the habit isn't scheduled.
    """
    untouched: list[tuple[str, str]] = []
    unfinished: list[tuple[str, str]] = []
    done: list[tuple[str, str]] = []
    resting: list[tuple[str, str]] = []
    groups = {_DONE: done, _RESTING: resting}
    for item in evaluation.habits:
        value = _value(item)
        if item.due or value == _DONE:
            other = unfinished if item.observations else untouched
            groups.get(value, other).append((item.habit.name, value))
    return [*untouched, *unfinished], done, resting


def _value(item: HabitDueEvaluation) -> str:
    """Name what was recorded today: a completion first, then the latest of the rest.

    A skip or a recorded miss leaves the habit open, with no word about it.
    """
    kinds = [event.kind for event in item.observations]
    if EventKind.COMPLETION in kinds:
        return _DONE
    words = {EventKind.PARTIAL: _PARTLY, EventKind.INTENTIONAL_REST: _RESTING}
    return next((words[kind] for kind in reversed(kinds) if kind in words), _OPEN)


def _short(name: str, longest: int) -> str:
    """Fit a name in its place, cutting between words where it can."""
    name = " ".join(name.split())
    if len(name) <= longest:
        return name
    return (name[:longest].rpartition(" ")[0] or name[: longest - 1]) + "…"
