"""Shared transport inputs for editing a Habit over HTTP and MCP."""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from habit_goblin.domain import Cadence, HabitPatch


class CadenceInput(BaseModel):
    """Transport schema for a complete cadence snapshot."""

    model_config = ConfigDict(extra="forbid")
    target: float = Field(gt=0, allow_inf_nan=False)
    target_unit: str = Field(min_length=1, max_length=100)
    frequency_unit: str
    days_of_week: tuple[str, ...] = ()

    def to_domain(self) -> Cadence:
        """Convert validated transport data to a domain value."""
        return Cadence(**self.model_dump())


class HabitPatchInput(BaseModel):
    """Editable Habit fields and optional effective-dated cadence."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=255)
    intention: str | None = None
    end_date: date | None = None
    review_date: date | None = None
    smallest_completion_unit: float | None = Field(default=None, gt=0)
    cadence: CadenceInput | None = None
    cadence_effective_on: date | None = None

    def to_domain(self) -> HabitPatch:
        """Convert validated transport data to a domain patch."""
        values = self.model_dump(exclude={"cadence"}, exclude_unset=True)
        if "cadence" in self.model_fields_set:
            values["cadence"] = (
                self.cadence.to_domain() if self.cadence is not None else None
            )
        return HabitPatch(**values)
