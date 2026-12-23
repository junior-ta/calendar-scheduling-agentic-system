r"""Exactly ten deterministic checks for the last component of the class demo.

From demo/: ..\.venv\Scripts\python.exe -m pytest -v test_cases.py
The agent demonstration uses real BullsAI. These tests exercise actual tools
and safety rules directly, without network calls or a fake agent mode.
"""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.errors import ToolError
from agent.policy import SchedulingPolicy
from agent.tools import (
    ApprovalGate, CalendarSnapshot, CalendarStore, Event, MeetingRequest,
    Priority, Proposal, Relocation, TimeWindow, apply_change, check_constraints,
    find_free_slots, find_relocation_slots, list_events,
)
from agent.workflow import State, Workflow


def window(start: str, end: str) -> TimeWindow:
    # Fixed synthetic Tuesday; all test timestamps use UTC.
    return TimeWindow(datetime.fromisoformat(f"2026-11-10T{start}:00+00:00"),
                      datetime.fromisoformat(f"2026-11-10T{end}:00+00:00"))


def research(*, movable=True) -> Event:
    return Event("research", "Research meeting", window("10:00", "11:00"),
                 Priority.HIGH, movable, True, (window("11:00", "13:00"),))


def booking(*, move=False, target=None) -> Proposal:
    request = MeetingRequest("advisor", "Advisor meeting", timedelta(hours=1),
                             window("10:00", "11:00").start, window("10:00", "13:00"),
                             Priority.HIGH, False, False)
    relocation = Relocation("research", target or window("11:00", "12:00")) if move else None
    return Proposal(request, window("10:00", "11:00"), relocation)


@pytest.fixture
def store(tmp_path):
    # Each write test gets its own source, policy and working copy.
    records = [{"id": "research", "title": "Research meeting",
                "start": "2026-11-10T10:00:00+00:00", "end": "2026-11-10T11:00:00+00:00",
                "priority": "HIGH", "movable": True, "time_flexible": True,
                "alternative_windows": [{"start": "2026-11-10T11:00:00+00:00",
                                         "end": "2026-11-10T13:00:00+00:00"}]}]
    (tmp_path / "calendar.json").write_text(json.dumps(records), encoding="utf-8")
    (tmp_path / "policy.json").write_text(json.dumps(SchedulingPolicy().to_dict()), encoding="utf-8")
    return CalendarStore(tmp_path)


def test_01_list_events_returns_intersecting_meeting():
    """Listing finds a meeting even when it starts before the requested window."""
    result = list_events(CalendarSnapshot((research(),)), window("10:30", "12:00"))
    assert [event.id for event in result] == ["research"]


def test_02_find_free_slots_excludes_busy_time():
    slots = find_free_slots(CalendarSnapshot((research(),)), timedelta(hours=1),
                             window("10:00", "13:00"), step=timedelta(hours=1))
    assert slots == (window("11:00", "12:00"), window("12:00", "13:00"))


def test_03_find_free_slots_respects_protected_block():
    protected = window("11:00", "12:00")
    policy = SchedulingPolicy(protected_blocks=((protected.start, protected.end),))
    slots = find_free_slots(CalendarSnapshot((research(),)), timedelta(hours=1),
                             window("10:00", "13:00"), step=timedelta(hours=1), policy=policy)
    assert slots == (window("12:00", "13:00"),)


def test_04_check_constraints_rejects_overlap():
    result = check_constraints(CalendarSnapshot((research(),)), booking())
    assert not result.valid and "overlap" in result.violations


def test_05_check_constraints_allows_movable_high_priority_relocation():
    result = check_constraints(CalendarSnapshot((research(),)), booking(move=True))
    assert result.valid and not result.violations


def test_06_check_constraints_protects_immovable_event():
    result = check_constraints(CalendarSnapshot((research(movable=False),)), booking(move=True))
    assert not result.valid and "event_immovable" in result.violations


def test_07_find_relocation_slots_stays_within_allowed_alternatives():
    slots = find_relocation_slots(CalendarSnapshot((research(),)), booking(), "research", step=timedelta(hours=1))
    assert slots == (window("11:00", "12:00"), window("12:00", "13:00"))


def test_08_apply_change_refuses_missing_approval(store):
    before = store.source_path.read_bytes()
    with pytest.raises(ToolError) as failure:
        apply_change(store, booking(move=True), "", ApprovalGate())
    assert failure.value.code == "approval_required"
    assert store.source_path.read_bytes() == before and not store.copy_path.exists()


def test_09_apply_change_commits_add_and_move_only_to_copy(store):
    before = store.source_path.read_bytes()
    proposal, gate = booking(move=True), ApprovalGate()
    # Simulate the trusted approval adapter; never obtain approval from a model.
    token = gate.approve(store, proposal)
    apply_change(store, proposal, token, gate)
    saved = {event.id: event.slot for event in store.load().events}
    assert saved == {"advisor": window("10:00", "11:00"), "research": window("11:00", "12:00")}
    assert store.source_path.read_bytes() == before


def test_10_fsm_stops_after_eight_candidate_attempts():
    flow = Workflow(state=State.SELECT_CANDIDATE)
    assert all(flow.next_candidate() for _ in range(8))
    assert flow.next_candidate() is False and flow.candidate_attempts == 8
