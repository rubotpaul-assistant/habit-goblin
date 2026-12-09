"""Repository contract with in-memory and service-owned SQLite storage."""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol

from habit_goblin.domain import (
    Cadence,
    CadenceRevision,
    Habit,
    HabitState,
    LifecycleEvent,
    Transition,
)

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType


class HabitRepository(Protocol):
    """Persistence operations required by the application service."""

    def add_habit(self, habit: Habit) -> None:
        """Persist a newly created Habit."""
        ...

    def get_habit(self, habit_id: str) -> Habit | None:
        """Load a Habit by its service-owned identifier."""
        ...

    def save_habit(self, habit: Habit) -> None:
        """Persist changes to an existing Habit."""
        ...

    def add_cadence_revision(self, revision: CadenceRevision) -> None:
        """Append one effective-dated cadence snapshot."""
        ...

    def cadence_history(self, habit_id: str) -> list[CadenceRevision]:
        """Return cadence snapshots in effective order."""
        ...

    def add_lifecycle_event(self, event: LifecycleEvent) -> None:
        """Append one real lifecycle transition."""
        ...

    def lifecycle_history(self, habit_id: str) -> list[LifecycleEvent]:
        """Return lifecycle transitions in occurrence order."""
        ...


class InMemoryHabitRepository:
    """Isolated repository used by domain tests and local adapters."""

    def __init__(self) -> None:
        self._habits: dict[str, Habit] = {}
        self._cadences: dict[str, list[CadenceRevision]] = {}
        self._events: dict[str, list[LifecycleEvent]] = {}

    def add_habit(self, habit: Habit) -> None:
        self._habits[habit.id] = deepcopy(habit)

    def get_habit(self, habit_id: str) -> Habit | None:
        habit = self._habits.get(habit_id)
        return deepcopy(habit) if habit is not None else None

    def save_habit(self, habit: Habit) -> None:
        self._habits[habit.id] = deepcopy(habit)

    def add_cadence_revision(self, revision: CadenceRevision) -> None:
        self._cadences.setdefault(revision.habit_id, []).append(revision)

    def cadence_history(self, habit_id: str) -> list[CadenceRevision]:
        return deepcopy(self._cadences.get(habit_id, []))

    def add_lifecycle_event(self, event: LifecycleEvent) -> None:
        self._events.setdefault(event.habit_id, []).append(event)

    def lifecycle_history(self, habit_id: str) -> list[LifecycleEvent]:
        return deepcopy(self._events.get(habit_id, []))


_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS habits (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL,
    intention TEXT,
    start_date TEXT NOT NULL,
    end_date TEXT,
    review_date TEXT,
    smallest_completion_unit REAL NOT NULL,
    state TEXT NOT NULL,
    paused_at TEXT,
    archived_at TEXT,
    cadence_json TEXT NOT NULL,
    integration_metadata_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cadence_revisions (
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    effective_on TEXT NOT NULL,
    cadence_json TEXT NOT NULL,
    PRIMARY KEY (habit_id, effective_on)
);

CREATE TABLE IF NOT EXISTS lifecycle_events (
    habit_id TEXT NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    transition TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (habit_id, transition, occurred_at)
);
"""


def _cadence_json(cadence: Cadence) -> str:
    return json.dumps(
        {
            "target": cadence.target,
            "target_unit": cadence.target_unit,
            "frequency_unit": cadence.frequency_unit,
            "days_of_week": cadence.days_of_week,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _cadence_from_json(payload: str) -> Cadence:
    value = json.loads(payload)
    return Cadence(
        target=float(value["target"]),
        target_unit=str(value["target_unit"]),
        frequency_unit=str(value["frequency_unit"]),
        days_of_week=tuple(value["days_of_week"]),
    )


def _optional_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def _optional_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


class SqliteHabitRepository:
    """Durable SQLite repository owned exclusively by Habit Goblin."""

    def __init__(self, database: str | Path) -> None:
        self._connection = sqlite3.connect(database)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(_SCHEMA)

    def close(self) -> None:
        """Close the underlying database connection."""
        self._connection.close()

    def __enter__(self) -> SqliteHabitRepository:
        return self

    def __exit__(
        self,
        _error_type: type[BaseException] | None,
        _error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()

    def add_habit(self, habit: Habit) -> None:
        self._connection.execute(
            """
            INSERT INTO habits (
                id, owner_id, name, intention, start_date, end_date, review_date,
                smallest_completion_unit, state, paused_at, archived_at,
                cadence_json, integration_metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self._habit_values(habit),
        )
        self._connection.commit()

    def get_habit(self, habit_id: str) -> Habit | None:
        row = self._connection.execute(
            "SELECT * FROM habits WHERE id = ?", (habit_id,)
        ).fetchone()
        return self._habit_from_row(row) if row is not None else None

    def save_habit(self, habit: Habit) -> None:
        values = self._habit_values(habit)
        self._connection.execute(
            """
            UPDATE habits SET
                owner_id = ?, name = ?, intention = ?, start_date = ?,
                end_date = ?, review_date = ?, smallest_completion_unit = ?,
                state = ?, paused_at = ?, archived_at = ?, cadence_json = ?,
                integration_metadata_json = ?
            WHERE id = ?
            """,
            (*values[1:], values[0]),
        )
        self._connection.commit()

    def add_cadence_revision(self, revision: CadenceRevision) -> None:
        self._connection.execute(
            """
            INSERT INTO cadence_revisions (habit_id, effective_on, cadence_json)
            VALUES (?, ?, ?)
            """,
            (
                revision.habit_id,
                revision.effective_on.isoformat(),
                _cadence_json(revision.cadence),
            ),
        )
        self._connection.commit()

    def cadence_history(self, habit_id: str) -> list[CadenceRevision]:
        rows = self._connection.execute(
            """
            SELECT effective_on, cadence_json
            FROM cadence_revisions
            WHERE habit_id = ?
            ORDER BY effective_on
            """,
            (habit_id,),
        ).fetchall()
        return [
            CadenceRevision(
                habit_id=habit_id,
                effective_on=date.fromisoformat(row["effective_on"]),
                cadence=_cadence_from_json(row["cadence_json"]),
            )
            for row in rows
        ]

    def add_lifecycle_event(self, event: LifecycleEvent) -> None:
        self._connection.execute(
            """
            INSERT INTO lifecycle_events (habit_id, transition, occurred_at)
            VALUES (?, ?, ?)
            """,
            (event.habit_id, event.transition.value, event.occurred_at.isoformat()),
        )
        self._connection.commit()

    def lifecycle_history(self, habit_id: str) -> list[LifecycleEvent]:
        rows = self._connection.execute(
            """
            SELECT transition, occurred_at
            FROM lifecycle_events
            WHERE habit_id = ?
            ORDER BY occurred_at
            """,
            (habit_id,),
        ).fetchall()
        return [
            LifecycleEvent(
                habit_id=habit_id,
                transition=Transition(row["transition"]),
                occurred_at=datetime.fromisoformat(row["occurred_at"]),
            )
            for row in rows
        ]

    @staticmethod
    def _habit_values(habit: Habit) -> tuple[object, ...]:
        return (
            habit.id,
            habit.owner_id,
            habit.name,
            habit.intention,
            habit.start_date.isoformat(),
            habit.end_date.isoformat() if habit.end_date is not None else None,
            habit.review_date.isoformat() if habit.review_date is not None else None,
            habit.smallest_completion_unit,
            habit.state.value,
            habit.paused_at.isoformat() if habit.paused_at is not None else None,
            habit.archived_at.isoformat() if habit.archived_at is not None else None,
            _cadence_json(habit.cadence),
            json.dumps(habit.integration_metadata, sort_keys=True),
        )

    @staticmethod
    def _habit_from_row(row: sqlite3.Row) -> Habit:
        metadata = json.loads(row["integration_metadata_json"])
        return Habit(
            id=row["id"],
            owner_id=row["owner_id"],
            name=row["name"],
            intention=row["intention"],
            start_date=date.fromisoformat(row["start_date"]),
            end_date=_optional_date(row["end_date"]),
            review_date=_optional_date(row["review_date"]),
            smallest_completion_unit=float(row["smallest_completion_unit"]),
            state=HabitState(row["state"]),
            paused_at=_optional_datetime(row["paused_at"]),
            archived_at=_optional_datetime(row["archived_at"]),
            cadence=_cadence_from_json(row["cadence_json"]),
            integration_metadata={
                str(key): str(value) for key, value in metadata.items()
            },
        )
