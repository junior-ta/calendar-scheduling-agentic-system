"""Tools for the bounded calendar scheduler.

Search results are chronological, not ranked by importance.

All intervals are [start, end): an event ending at 11 can precede one at 11.

Use offset-aware datetimes. We normalize to UTC so arithmetic is unambiguous
across daylight-saving transitions. Allowed windows are explicit hard limits;
neither HIGH priority nor time_flexible grants permission to invent a window.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

from agent.errors import ToolError
from agent.guardrails import resolve_data_path
from agent.policy import EST, SchedulingPolicy


class Priority(str, Enum):
    HIGH = "HIGH"
    LOW = "LOW"


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ToolError("Times must be offset-aware datetime values", code="bad_datetime")
    return value.astimezone(timezone.utc)


def _boolean(value: bool, name: str) -> None:
    # bool('false') is True, so do not coerce JSON strings into permissions.
    if type(value) is not bool:
        raise ToolError(f"{name} must be a boolean", code="bad_arguments")


def _text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{name} must be nonempty text", code="bad_arguments")


@dataclass(frozen=True)
class TimeWindow:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", _utc(self.start))
        object.__setattr__(self, "end", _utc(self.end))
        if self.start >= self.end:
            raise ToolError("A time window must have start < end", code="bad_range")

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    def contains(self, other: TimeWindow) -> bool:
        # The entire meeting must fit, not just its start time.
        return self.start <= other.start and other.end <= self.end


def _overlaps(a: TimeWindow, b: TimeWindow) -> bool:
    return a.start < b.end and b.start < a.end


@dataclass(frozen=True)
class Event:
    id: str
    title: str
    slot: TimeWindow
    priority: Priority
    movable: bool
    time_flexible: bool
    alternative_windows: tuple[TimeWindow, ...] = ()

    def __post_init__(self) -> None:
        _text(self.id, "Event id")
        _text(self.title, "Event title")
        if not isinstance(self.slot, TimeWindow):
            raise ToolError("Event slot must be a TimeWindow")
        if not isinstance(self.priority, Priority):
            raise ToolError("Priority must be Priority.HIGH or Priority.LOW")
        _boolean(self.movable, "movable")
        _boolean(self.time_flexible, "time_flexible")
        windows = tuple(self.alternative_windows)
        if any(not isinstance(w, TimeWindow) for w in windows):
            raise ToolError("Alternative windows must be TimeWindow values")
        object.__setattr__(self, "alternative_windows", windows)


@dataclass(frozen=True)
class MeetingRequest:
    """A fixed request uses preferred_start; a flexible one stays in window.

    The window is a continuous allowed interval, not an implicit daily-hours
    rule. For relocation, events can have multiple separate allowed windows.
    """

    id: str
    title: str
    duration: timedelta
    preferred_start: datetime
    window: TimeWindow
    priority: Priority
    movable: bool
    time_flexible: bool

    def __post_init__(self) -> None:
        _positive_duration(self.duration)
        object.__setattr__(self, "preferred_start", _utc(self.preferred_start))
        if not isinstance(self.window, TimeWindow):
            raise ToolError("Request window must be a TimeWindow")
        preferred = TimeWindow(self.preferred_start, self.preferred_start + self.duration)
        if not self.window.contains(preferred):
            raise ToolError("Preferred meeting must fit inside the request window")
        # Reuse Event's validation instead of maintaining two attribute rules.
        self.as_event(preferred)

    def as_event(self, slot: TimeWindow) -> Event:
        return Event(self.id, self.title, slot, self.priority, self.movable,
                     self.time_flexible, (self.window,) if self.time_flexible else ())


@dataclass(frozen=True)
class Relocation:
    event_id: str
    target: TimeWindow

    def __post_init__(self) -> None:
        _text(self.event_id, "Relocation event id")
        if not isinstance(self.target, TimeWindow):
            raise ToolError("Relocation target must be a TimeWindow")


@dataclass(frozen=True)
class Proposal:
    request: MeetingRequest
    placement: TimeWindow
    # One optional move structurally excludes chains of displaced events.
    relocation: Relocation | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request, MeetingRequest):
            raise ToolError("Proposal request must be a MeetingRequest")
        if not isinstance(self.placement, TimeWindow):
            raise ToolError("Proposal placement must be a TimeWindow")
        if self.relocation is not None and not isinstance(self.relocation, Relocation):
            raise ToolError("A proposal permits at most one Relocation")


@dataclass(frozen=True)
class ConstraintResult:
    valid: bool
    violations: tuple[str, ...]
    conflicts: tuple[str, ...]


@dataclass(frozen=True)
class CalendarSnapshot:
    """Immutable, validated single-calendar state; no overlapping events."""

    events: tuple[Event, ...]

    def __post_init__(self) -> None:
        events = tuple(self.events)
        if any(not isinstance(e, Event) for e in events):
            raise ToolError("Calendar entries must be Event values")
        if len({e.id for e in events}) != len(events):
            raise ToolError("Calendar event ids must be unique")
        ordered = sorted(events, key=lambda e: (e.slot.start, e.id))
        if any(_overlaps(a.slot, b.slot) for a, b in zip(ordered, ordered[1:])):
            raise ToolError("Calendar already contains overlapping events")
        object.__setattr__(self, "events", tuple(ordered))


#-------TOOL 1------
def list_events(calendar: CalendarSnapshot, window: TimeWindow, *,
                policy: SchedulingPolicy | None = None) -> tuple[Event, ...]:
    """Return every intersecting event, including events spanning the window."""
    (policy or SchedulingPolicy()).validate_range(window.start, window.end)
    return tuple(e for e in calendar.events if _overlaps(e.slot, window))


def _positive_duration(value: timedelta) -> None:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise ToolError("Duration and step must be positive timedeltas", code="invalid_duration")

#------TOOL 2--------
def find_free_slots(
    calendar: CalendarSnapshot,
    duration: timedelta,
    window: TimeWindow,
    *,
    step: timedelta | None = None,
    limit: int | None = None,
    max_checks: int | None = None,
    policy: SchedulingPolicy | None = None,
) -> tuple[TimeWindow, ...]:
    """Enumerate grid-aligned slots anchored at window.start, earliest first.

    limit caps returned candidates; max_checks bounds computational work even
    when every slot is occupied. Exhausting max_checks raises an explicit error
    so a truncated search is never mistaken for proof of infeasibility.
    """
    _positive_duration(duration)
    policy = policy or SchedulingPolicy()
    policy.validate_range(window.start, window.end)
    if not policy.duration_allowed(duration):
        raise ToolError("Duration is outside configured bounds", code="invalid_duration")
    step, limit, max_checks = _search_options(policy, step, limit, max_checks)
    result = []
    start = window.start
    checks = 0
    if duration > window.duration:
        return ()
    while start <= window.end - duration:
        if checks >= max_checks:
            raise ToolError("Search budget exhausted; feasibility is unknown", code="search_budget_exhausted")
        checks += 1
        candidate = TimeWindow(start, start + duration)
        if (not policy.slot_violations(candidate.start, candidate.end)
                and not any(_overlaps(candidate, e.slot) for e in calendar.events)):
            result.append(candidate)
            if len(result) == limit:
                break
        if step > window.end - start:
            break
        start += step
    return tuple(result)


def _relocated(event: Event, target: TimeWindow) -> Event:
    return Event(event.id, event.title, target, event.priority, event.movable,
                 event.time_flexible, event.alternative_windows)


def _search_options(policy: SchedulingPolicy, step: timedelta | None,
                    limit: int | None, max_checks: int | None) -> tuple[timedelta, int, int]:
    step = timedelta(minutes=policy.step_minutes) if step is None else step
    _positive_duration(step)
    limit = policy.max_candidates if limit is None else limit
    max_checks = policy.max_search_checks if max_checks is None else max_checks
    for name, value, cap in (("limit", limit, policy.max_candidates),
                             ("max_checks", max_checks, policy.max_search_checks)):
        if type(value) is not int or not 0 < value <= cap:
            raise ToolError(f"{name} must be a positive integer <= {cap}", code="invalid_search_limit")
    return step, limit, max_checks

#------TOOL 3--------
def check_constraints(calendar: CalendarSnapshot, proposal: Proposal, *,
                      policy: SchedulingPolicy | None = None) -> ConstraintResult:
    """Validate the final add-plus-optional-move together, without changing data.

    Priority is deliberately absent from permission checks. Explicit allowed
    alternative windows can authorize a movable event even if time_flexible
    is false. Without such windows, no relocation is allowed.
    """
    request, placement = proposal.request, proposal.placement
    policy = policy or SchedulingPolicy()
    violations: list[str] = []
    conflicts: set[str] = set()
    if not policy.duration_allowed(request.duration):
        violations.append("invalid_duration")
    try:
        policy.validate_range(request.window.start, request.window.end)
    except ToolError as exc:
        violations.append(exc.code)
    violations.extend(policy.slot_violations(placement.start, placement.end))
    if placement.duration != request.duration:
        violations.append("request_duration_changed")
    if not request.window.contains(placement):
        violations.append("outside_request_window")
    if not request.time_flexible and placement.start != request.preferred_start:
        violations.append("fixed_request_time_changed")
    if any(e.id == request.id for e in calendar.events):
        violations.append("duplicate_event_id")

    events = list(calendar.events)
    move = proposal.relocation
    if move is not None:
        existing = next((e for e in events if e.id == move.event_id), None)
        if existing is None:
            violations.append("unknown_relocation_event")
        else:
            if not policy.duration_allowed(move.target.duration):
                violations.append("invalid_relocation_duration")
            violations.extend(policy.slot_violations(move.target.start, move.target.end))
            if not existing.movable:
                violations.append("event_immovable")
            if move.target == existing.slot:
                violations.append("relocation_unchanged")
            if move.target.duration != existing.slot.duration:
                violations.append("relocation_duration_changed")
            if not any(w.contains(move.target) for w in existing.alternative_windows):
                violations.append("outside_alternative_windows")
            events[events.index(existing)] = _relocated(existing, move.target)

    # Checking ALL final pairs catches both the new meeting and the moved event
    # colliding with something else. No second relocation is attempted.
    events.append(request.as_event(placement))
    for index, a in enumerate(events):
        for b in events[index + 1:]:
            if _overlaps(a.slot, b.slot):
                conflicts.update((a.id, b.id))
    if conflicts:
        violations.append("overlap")
    return ConstraintResult(not violations, tuple(dict.fromkeys(violations)), tuple(sorted(conflicts)))

#------TOOL 4--------
def find_relocation_slots(
    calendar: CalendarSnapshot,
    proposal: Proposal,
    event_id: str,
    *,
    step: timedelta | None = None,
    limit: int | None = None,
    max_checks: int | None = None,
    policy: SchedulingPolicy | None = None,
) -> tuple[TimeWindow, ...]:
    """Find valid places for ONE occupant while reserving the incoming slot.

    This does not mutate a proposal or calendar. Each returned target has been
    checked as part of the whole proposal, not merely as an isolated free slot.
    """
    if proposal.relocation is not None:
        raise ToolError("Relocation search requires a proposal without a move")
    policy = policy or SchedulingPolicy()
    step, limit, max_checks = _search_options(policy, step, limit, max_checks)
    policy.validate_range(proposal.request.window.start, proposal.request.window.end)
    event = next((e for e in calendar.events if e.id == event_id), None)
    if event is None:
        raise ToolError("Unknown relocation event", code="unknown_event")
    if not event.movable or not event.alternative_windows:
        return ()
    # Bound the whole relocation horizon, not each alternative independently.
    policy.validate_range(min(w.start for w in event.alternative_windows),
                          max(w.end for w in event.alternative_windows))
    candidates: set[TimeWindow] = set()
    checks = 0
    for window in event.alternative_windows:
        start = window.start
        if event.slot.duration > window.duration:
            continue
        while start <= window.end - event.slot.duration:
            if checks >= max_checks:
                raise ToolError("Search budget exhausted; feasibility is unknown", code="search_budget_exhausted")
            checks += 1
            target = TimeWindow(start, start + event.slot.duration)
            candidate = Proposal(proposal.request, proposal.placement, Relocation(event_id, target))
            if check_constraints(calendar, candidate, policy=policy).valid:
                candidates.add(target)
            if step > window.end - start:
                break
            start += step
    # Sorting after deduplication gives a stable order even for unsorted windows.
    return tuple(sorted(candidates, key=lambda w: w.start)[:limit])


def _window_dict(window: TimeWindow) -> dict:
    return {"start": window.start.isoformat(), "end": window.end.isoformat()}


def _event_dict(event: Event) -> dict:
    return {"id": event.id, "title": event.title, **_window_dict(event.slot),
            "priority": event.priority.value, "movable": event.movable,
            "time_flexible": event.time_flexible,
            "alternative_windows": [_window_dict(w) for w in event.alternative_windows]}


def _calendar_event_dict(event: Event) -> dict:
    """Save readable EST times; internal comparisons and approval hashes stay UTC."""
    def est_window(window: TimeWindow) -> dict:
        return {"start": window.start.astimezone(EST).isoformat(),
                "end": window.end.astimezone(EST).isoformat()}

    record = _event_dict(event)
    record.update(est_window(event.slot))
    record["alternative_windows"] = [est_window(w) for w in event.alternative_windows]
    return record


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _snapshot_digest(calendar: CalendarSnapshot) -> str:
    return hashlib.sha256(_canonical([_event_dict(e) for e in calendar.events]).encode()).hexdigest()


def _proposal_dict(proposal: Proposal) -> dict:
    request = proposal.request
    return {"new_event": _event_dict(request.as_event(proposal.placement)),
            "request_window": _window_dict(request.window),
            "preferred_start": request.preferred_start.isoformat(),
            "duration": str(request.duration),
            "relocation": None if proposal.relocation is None else {
                "event_id": proposal.relocation.event_id,
                "target": _window_dict(proposal.relocation.target)}}


def _parse_window(value: dict) -> TimeWindow:
    _fields(value, {"start", "end"})
    return TimeWindow(_iso(value["start"]), _iso(value["end"]))


def _fields(value, required, optional=frozenset()):
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - optional:
        raise ToolError("Missing or unknown JSON fields", code="bad_arguments")


def _iso(value: str) -> datetime:
    try:
        if not isinstance(value, str):
            raise ValueError()
        return _utc(datetime.fromisoformat(value))
    except (TypeError, ValueError) as exc:
        raise ToolError("Expected an offset-aware ISO timestamp", code="bad_datetime") from exc


def event_from_dict(value: dict) -> Event:
    """Strict JSON boundary; do not coerce strings into permission booleans."""
    _fields(value, {"id", "title", "start", "end", "priority", "movable", "time_flexible"},
            {"alternative_windows"})
    try:
        alternatives = value.get("alternative_windows", [])
        if not isinstance(alternatives, list):
            raise ToolError("alternative_windows must be an array", code="bad_arguments")
        return Event(value["id"], value["title"],
                     TimeWindow(_iso(value["start"]), _iso(value["end"])), Priority(value["priority"]),
                     value["movable"], value["time_flexible"], tuple(_parse_window(w) for w in alternatives))
    except (ValueError, TypeError) as exc:
        if isinstance(exc, ToolError):
            raise
        raise ToolError("Malformed event", code="malformed_event") from exc


def proposal_from_dict(value: dict) -> Proposal:
    _fields(value, {"request", "placement"}, {"relocation"})
    request = value["request"]
    _fields(request, {"id", "title", "duration_minutes", "preferred_start", "window",
                      "priority", "movable", "time_flexible"})
    if type(request["duration_minutes"]) is not int or not 0 < request["duration_minutes"] <= 1440 * 366:
        raise ToolError("duration_minutes must be a positive bounded integer", code="invalid_duration")
    try:
        typed_request = MeetingRequest(request["id"], request["title"],
                                       timedelta(minutes=request["duration_minutes"]),
                                       _iso(request["preferred_start"]), _parse_window(request["window"]),
                                       Priority(request["priority"]), request["movable"], request["time_flexible"])
        move = value.get("relocation")
        if move is not None:
            _fields(move, {"event_id", "target"})
            move = Relocation(move["event_id"], _parse_window(move["target"]))
        return Proposal(typed_request, _parse_window(value["placement"]), move)
    except (ValueError, TypeError, OverflowError) as exc:
        if isinstance(exc, ToolError):
            raise
        raise ToolError("Malformed proposal", code="bad_arguments") from exc


class CalendarStore:
    """Read a synthetic JSON array; write only to a separate working copy.

    Existing working copies become the active calendar on subsequent reads.
    Construct this in trusted application code, never from LLM-selected paths.
    The adjacent lock file coordinates cooperating local writers; this is not
    protection against an external process deliberately ignoring the lock.
    """

    def __init__(self, data_dir: str | Path, *, source_name="calendar.json",
                 copy_name="calendar_working.json", policy_name="policy.json"):
        # Only startup code sets the root. Store relative names so every later
        # operation resolves containment again (including changed symlinks).
        self.data_dir = Path(data_dir).resolve()
        self.source_name, self.copy_name, self.policy_name = source_name, copy_name, policy_name
        self._check_paths()

    @property
    def source_path(self) -> Path:
        return resolve_data_path(self.data_dir, self.source_name)

    @property
    def copy_path(self) -> Path:
        return resolve_data_path(self.data_dir, self.copy_name)

    @property
    def policy_path(self) -> Path:
        return resolve_data_path(self.data_dir, self.policy_name)

    def _check_paths(self) -> None:
        paths = [self.source_path, self.copy_path, self.policy_path]
        if len(set(paths)) != 3 or any(a.exists() and b.exists() and a.samefile(b)
                                    for i, a in enumerate(paths) for b in paths[i + 1:]):
            raise ToolError("Source, policy and working copy must be different files", code="invalid_store")
        if (self.data_dir / self.copy_name).is_symlink():
            raise ToolError("Working copy cannot be a symlink", code="path_outside_data")

    def load_policy(self) -> SchedulingPolicy:
        self._check_paths()
        try:
            value = json.loads(self.policy_path.read_text(encoding="utf-8"))
            return SchedulingPolicy.from_dict(value)
        except FileNotFoundError as exc:
            raise ToolError("Policy file is missing", code="data_missing") from exc
        except ToolError:
            raise
        except (OSError, ValueError) as exc:
            raise ToolError("Cannot load policy", code="invalid_policy") from exc

    def load(self) -> CalendarSnapshot:
        self._check_paths()
        path = self.copy_path if self.copy_path.exists() else self.source_path
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ToolError("Calendar JSON must be an array")
            events = tuple(event_from_dict(r) for r in records)
            return CalendarSnapshot(events)
        except FileNotFoundError as exc:
            raise ToolError("Calendar file is missing", code="data_missing") from exc
        except ToolError as exc:
            raise ToolError(f"Cannot load calendar: {exc}", code="malformed_event") from exc
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ToolError(f"Cannot load calendar: {exc}", code="data_invalid") from exc

    @property
    def identity(self) -> str:
        return _canonical([str(self.data_dir), str(self.source_path), str(self.copy_path), str(self.policy_path)])


class ApprovalGate:
    """Process-local, one-use approval capabilities for exact proposals.

    approve() is a TRUSTED human-adapter entry point, not an LLM tool. In a
    FSM call it only after displaying the complete proposal and receiving
    an explicit approval. This library cannot authenticate a human by itself.
    Restarting the process discards all outstanding approvals.
    """

    def __init__(self) -> None:
        self._tokens: dict[str, tuple[str, str, str, str]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _binding(store: CalendarStore, calendar: CalendarSnapshot, proposal: Proposal,
                 policy: SchedulingPolicy) -> tuple[str, str, str, str]:
        return store.identity, _snapshot_digest(calendar), _canonical(_proposal_dict(proposal)), _canonical(policy.to_dict())

    def approve(self, store: CalendarStore, proposal: Proposal, *,
                expected_calendar: CalendarSnapshot | None = None,
                expected_policy: SchedulingPolicy | None = None) -> str:
        with self._lock:
            calendar = store.load()
            policy = store.load_policy()
            # The controller supplies the snapshot shown to the human. A change
            # during the approval prompt must not silently become approved.
            if ((expected_calendar is not None and _snapshot_digest(calendar) != _snapshot_digest(expected_calendar))
                    or (expected_policy is not None and policy.to_dict() != expected_policy.to_dict())):
                raise ToolError("Calendar or policy changed during human review", code="stale_approval")
            result = check_constraints(calendar, proposal, policy=policy)
            if not result.valid:
                raise ToolError(f"Cannot approve invalid proposal: {result.violations}", code="constraint_violation")
            token = secrets.token_urlsafe(32)
            self._tokens[token] = self._binding(store, calendar, proposal, policy)
            return token

#------TOOL 5--------
def apply_change(
    store: CalendarStore, proposal: Proposal, approval_token: str, approvals: ApprovalGate,
) -> CalendarSnapshot:
    """Revalidate, then atomically commit the add and optional move to the COPY.

    No retry occurs. Missing, forged, reused, altered, or stale approvals fail.
    A same-directory temporary file plus os.replace prevents partial JSON and
    ensures the add and move become visible together. The source is never a
    write target. Failed writes leave the token available for an explicit retry.
    """
    with approvals._lock:
        if not isinstance(approval_token, str) or approval_token not in approvals._tokens:
            raise ToolError("Explicit human approval required", code="approval_required")
        store._check_paths()
        lock_path = resolve_data_path(store.data_dir, str(store.copy_path.relative_to(store.data_dir)) + ".lock")
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as exc:
            raise ToolError("Cannot acquire calendar write lock", code="write_locked") from exc
        temp_path: str | None = None
        try:
            os.close(lock_fd)
            calendar = store.load()
            policy = store.load_policy()
            binding = approvals._binding(store, calendar, proposal, policy)
            if approvals._tokens[approval_token] != binding:
                raise ToolError("Approval is stale or does not match this exact proposal/calendar", code="stale_approval")
            result = check_constraints(calendar, proposal, policy=policy)
            if not result.valid:
                raise ToolError(f"Constraint validation failed: {result.violations}", code="constraint_violation")
            events = list(calendar.events)
            if proposal.relocation is not None:
                move = proposal.relocation
                events = [_relocated(e, move.target) if e.id == move.event_id else e for e in events]
            events.append(proposal.request.as_event(proposal.placement))
            updated = CalendarSnapshot(tuple(events))
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=store.copy_path.parent,
                                             prefix=".calendar-", suffix=".tmp", delete=False) as handle:
                temp_path = handle.name
                json.dump([_calendar_event_dict(e) for e in updated.events], handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            # Catch calendar changes occurring while the replacement was built.
            if (_snapshot_digest(store.load()) != _snapshot_digest(calendar)
                    or store.load_policy().to_dict() != policy.to_dict()):
                raise ToolError("Calendar changed during write; request approval again", code="stale_calendar")
            os.replace(temp_path, store.copy_path)
            temp_path = None
            del approvals._tokens[approval_token]
            return updated
        except OSError as exc:
            raise ToolError(f"Atomic write failed: {exc}", code="write_failed") from exc
        finally:
            if temp_path is not None:
                Path(temp_path).unlink(missing_ok=True)
            lock_path.unlink(missing_ok=True)
