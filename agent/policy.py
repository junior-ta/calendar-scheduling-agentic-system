"""Hard scheduling rules and bounded-search configuration.

Working hours recur in the configured local timezone. Protected blocks are
explicit, offset-aware intervals. No model can waive these rules at runtime.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.errors import ToolError

# Presentation convention: EST is always UTC-05:00, including summer dates.
EST = timezone(timedelta(hours=-5), name="EST")


def _integer(value: object, name: str, minimum: int = 1) -> None:
    if type(value) is not int or value < minimum:
        raise ToolError(f"{name} must be an integer >= {minimum}", code="invalid_policy")


def _clock(value: str) -> time:
    try:
        if not isinstance(value, str) or len(value) != 5:
            raise ValueError()
        result = time.fromisoformat(value)
        if result.isoformat(timespec="minutes") != value or result.tzinfo is not None:
            raise ValueError()
        return result
    except ValueError as exc:
        raise ToolError("Working hours require HH:MM", code="invalid_policy") from exc


@dataclass(frozen=True)
class SchedulingPolicy:
    # Defaults are explicit and useful for isolated typed-tool tests. The JSON
    # adapter and writer always use the policy loaded from the configured store.
    timezone_name: str = "UTC"
    working_start: str = "09:00"
    working_end: str = "17:00"
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    protected_blocks: tuple[tuple[datetime, datetime], ...] = ()
    max_range_days: int = 31
    min_duration_minutes: int = 5
    max_duration_minutes: int = 480
    max_candidates: int = 5
    step_minutes: int = 15
    max_search_checks: int = 10000

    def __post_init__(self) -> None:
        try:
            if not isinstance(self.timezone_name, str):
                raise ValueError()
            # Fixed offsets work without the platform timezone database.
            if self.timezone_name not in ("UTC", "EST"):
                ZoneInfo(self.timezone_name)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ToolError("Unknown timezone or missing tzdata package", code="invalid_policy") from exc
        if _clock(self.working_start) >= _clock(self.working_end):
            raise ToolError("Working hours must start and end on one day", code="invalid_policy")
        try:
            days = tuple(self.weekdays)
            blocks = tuple(tuple(b) for b in self.protected_blocks)
        except TypeError as exc:
            raise ToolError("Invalid weekdays or protected blocks", code="invalid_policy") from exc
        if not days or any(type(d) is not int or d not in range(7) for d in days) or len(set(days)) != len(days):
            raise ToolError("Weekdays must be unique integers from 0 to 6", code="invalid_policy")
        normalized = []
        for block in blocks:
            if len(block) != 2 or any(not isinstance(t, datetime) or t.utcoffset() is None for t in block):
                raise ToolError("Protected blocks need two offset-aware timestamps", code="invalid_policy")
            start, end = (t.astimezone(timezone.utc) for t in block)
            if start >= end:
                raise ToolError("Protected block start must precede end", code="invalid_policy")
            normalized.append((start, end))
        object.__setattr__(self, "weekdays", days)
        object.__setattr__(self, "protected_blocks", tuple(sorted(normalized)))
        for name in ("max_range_days", "min_duration_minutes", "max_duration_minutes",
                     "max_candidates", "step_minutes", "max_search_checks"):
            _integer(getattr(self, name), name)
        if self.min_duration_minutes > self.max_duration_minutes:
            raise ToolError("Duration bounds contradict each other", code="invalid_policy")

    @property
    def tz(self) -> tzinfo:
        if self.timezone_name == "EST":
            return EST
        return timezone.utc if self.timezone_name == "UTC" else ZoneInfo(self.timezone_name)

    def validate_range(self, start: datetime, end: datetime) -> None:
        if end - start > timedelta(days=self.max_range_days):
            raise ToolError("Time window exceeds configured search range", code="range_too_wide")

    def duration_allowed(self, duration: timedelta) -> bool:
        return timedelta(minutes=self.min_duration_minutes) <= duration <= timedelta(minutes=self.max_duration_minutes)

    def slot_violations(self, start: datetime, end: datetime) -> list[str]:
        """Evaluate the entire affected slot, including its end boundary."""
        violations = []
        a, b = start.astimezone(self.tz), end.astimezone(self.tz)
        if (a.date() != b.date() or a.weekday() not in self.weekdays
                or a.time() < _clock(self.working_start) or b.time() > _clock(self.working_end)):
            violations.append("outside_working_hours")
        if any(start < protected_end and protected_start < end
               for protected_start, protected_end in self.protected_blocks):
            violations.append("protected_block")
        return violations

    def to_dict(self) -> dict:
        return {"timezone": self.timezone_name,
                "working_hours": {"start": self.working_start, "end": self.working_end,
                                  "weekdays": list(self.weekdays)},
                "protected_blocks": [{"start": a.isoformat(), "end": b.isoformat()}
                                     for a, b in self.protected_blocks],
                "search": {name: getattr(self, name) for name in (
                    "max_range_days", "min_duration_minutes", "max_duration_minutes",
                    "max_candidates", "step_minutes", "max_search_checks")}}

    @classmethod
    def from_dict(cls, value: dict) -> SchedulingPolicy:
        """Reject misspelled configuration instead of silently losing a rule."""
        try:
            _keys(value, {"timezone", "working_hours", "protected_blocks", "search"})
            hours = value["working_hours"]
            _keys(hours, {"start", "end", "weekdays"})
            search = value["search"]
            _keys(search, {"max_range_days", "min_duration_minutes", "max_duration_minutes",
                           "max_candidates", "step_minutes", "max_search_checks"})
            if not isinstance(value["protected_blocks"], list) or not isinstance(hours["weekdays"], list):
                raise ValueError()
            blocks = []
            for block in value["protected_blocks"]:
                _keys(block, {"start", "end"})
                blocks.append((datetime.fromisoformat(block["start"]), datetime.fromisoformat(block["end"])))
            return cls(value["timezone"], hours["start"], hours["end"], tuple(hours["weekdays"]),
                       tuple(blocks), **search)
        except ToolError:
            raise
        except (TypeError, ValueError, KeyError) as exc:
            raise ToolError("Malformed policy configuration", code="invalid_policy") from exc


def _keys(value: object, expected: set[str]) -> None:
    if not isinstance(value, dict) or set(value) != expected:
        raise ToolError("Policy has missing or unknown fields", code="invalid_policy")
