"""Authoritative tests for the current calendar tools, policy, and JSON API.

Run: python -m pytest -q tests/test_tools.py
The synthetic fixtures are local to this file. No LLM or FSM is required.
The earlier interface-specific suite is retired; current tests are consolidated
here without dropping the typed-tool or policy/API regression cases.
"""

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from agent.errors import ToolError
from agent.guardrails import resolve_data_path
from agent.policy import SchedulingPolicy
from agent.tool_api import apply_change_json, call_tool
from agent.tools import (
    ApprovalGate, CalendarSnapshot, CalendarStore, Event, MeetingRequest,
    Priority, Proposal, Relocation, TimeWindow, _overlaps, apply_change,
    check_constraints, find_free_slots, find_relocation_slots, list_events,
    proposal_from_dict,
)


# PART 1: typed models and the five tools.
# model_store uses a synthetic source.json plus a separate working.json.

def instant(clock):
    return datetime.fromisoformat(f"2026-11-10T{clock}:00+00:00")


def window(start, end):
    return TimeWindow(instant(start), instant(end))


def event(id="busy", start="10:00", end="11:00", *, movable=True,
          priority=Priority.HIGH, flexible=True, alternatives=None):
    return Event(id, f"Synthetic {id}", window(start, end), priority, movable,
                 flexible, (window("11:00", "14:00"),) if alternatives is None else alternatives)


def request(*, flexible=False):
    return MeetingRequest("new", "Synthetic advisor meeting", timedelta(hours=1),
                          instant("10:00"), window("09:00", "15:00"),
                          Priority.HIGH, True, flexible)


def proposal(*, flexible=False, placement=None, move=None):
    return Proposal(request(flexible=flexible), placement or window("10:00", "11:00"), move)


def calendar(*events):
    return CalendarSnapshot(events)


def write_source(path, events):
    # Spell out the public JSON format rather than relying on private serializers.
    records = [{"id": e.id, "title": e.title, "start": e.slot.start.isoformat(),
                "end": e.slot.end.isoformat(), "priority": e.priority.value,
                "movable": e.movable, "time_flexible": e.time_flexible,
                "alternative_windows": [
                    {"start": w.start.isoformat(), "end": w.end.isoformat()}
                    for w in e.alternative_windows]} for e in events]
    path.write_text(json.dumps(records), encoding="utf-8")


@pytest.fixture
def model_store(tmp_path):
    source = tmp_path / "source.json"
    write_source(source, [event()])
    (tmp_path / "policy.json").write_text(json.dumps(SchedulingPolicy().to_dict()), encoding="utf-8")
    return CalendarStore(tmp_path, source_name="source.json", copy_name="working.json")


@pytest.fixture
def valid_move():
    # HIGH occupant moves to its allowed alternative while the new event takes
    # 10-11. Approval must cover BOTH operations as a single transaction.
    return proposal(move=Relocation("busy", window("11:00", "12:00")))


@pytest.mark.parametrize("a,b,expected", [
    (("10:00", "11:00"), ("10:30", "11:30"), True),
    (("10:00", "11:00"), ("11:00", "12:00"), False),
    (("10:00", "12:00"), ("10:30", "11:00"), True),
    (("10:00", "11:00"), ("10:00", "11:00"), True),
    (("10:00", "11:00"), ("12:00", "13:00"), False),
])
def test_overlap_and_symmetry(a, b, expected):
    assert _overlaps(window(*a), window(*b)) is expected
    assert _overlaps(window(*b), window(*a)) is expected


@pytest.mark.parametrize("start,end", [("11:00", "10:00"), ("10:00", "10:00")])
def test_window_rejects_nonpositive_length(start, end):
    with pytest.raises(ToolError):
        window(start, end)


def test_naive_times_are_rejected():
    with pytest.raises(ToolError, match="offset-aware"):
        TimeWindow(datetime(2026, 11, 10, 10), instant("11:00"))


@pytest.mark.parametrize("date", ["2026-11-10", "2026-07-14"])
def test_two_pm_is_saved_as_two_pm_est_year_round(tmp_path, date):
    # Summer is deliberate: our presentation convention never switches to EDT.
    policy = SchedulingPolicy(timezone_name="EST")
    assert policy.tz.utcoffset(None) == timedelta(hours=-5)
    (tmp_path / "calendar.json").write_text("[]", encoding="utf-8")
    (tmp_path / "policy.json").write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    store = CalendarStore(tmp_path)
    start = datetime.fromisoformat(f"{date}T14:00:00-05:00")
    slot = TimeWindow(start, start + timedelta(hours=1))
    req = MeetingRequest("study", "Study session", timedelta(hours=1), start,
                         slot, Priority.HIGH, False, False)
    plan = Proposal(req, slot)
    approvals = ApprovalGate()
    token = approvals.approve(store, plan)
    result = apply_change(store, plan, token, approvals)

    saved = json.loads(store.copy_path.read_text(encoding="utf-8"))[0]
    assert saved["start"] == f"{date}T14:00:00-05:00"
    assert saved["end"] == f"{date}T15:00:00-05:00"
    assert store.load() == result  # Saving in EST preserves the actual instant.
    assert store.source_path.read_text(encoding="utf-8") == "[]"


def test_saved_relocation_and_allowed_windows_use_est(model_store, valid_move):
    source_before = model_store.source_path.read_bytes()
    approvals = ApprovalGate()
    token = approvals.approve(model_store, valid_move)
    result = apply_change(model_store, valid_move, token, approvals)
    records = json.loads(model_store.copy_path.read_text(encoding="utf-8"))
    for record in records:
        for interval in [record, *record["alternative_windows"]]:
            assert interval["start"].endswith("-05:00")
            assert interval["end"].endswith("-05:00")
    assert store_events_by_id(model_store.load()) == store_events_by_id(result)
    assert model_store.source_path.read_bytes() == source_before


def store_events_by_id(snapshot):
    return {event.id: event for event in snapshot.events}


def test_offset_times_normalize_to_same_instant():
    assert TimeWindow(datetime.fromisoformat("2026-11-10T05:00:00-05:00"),
                      datetime.fromisoformat("2026-11-10T06:00:00-05:00")) == window("10:00", "11:00")


def test_fall_back_transition_uses_elapsed_time_not_wall_clock():
    repeated_hour = TimeWindow(datetime.fromisoformat("2026-11-01T01:30:00-04:00"),
                               datetime.fromisoformat("2026-11-01T01:30:00-05:00"))
    assert repeated_hour.duration == timedelta(hours=1)


@pytest.mark.parametrize("changes", [
    {"duration": timedelta(0)}, {"duration": 60},
    {"preferred_start": instant("14:30")}, {"time_flexible": "false"},
])
def test_request_rejects_invalid_fields(changes):
    with pytest.raises(ToolError):
        replace(request(), **changes)


@pytest.mark.parametrize("field,value", [("movable", "false"), ("time_flexible", 1),
                                         ("priority", "MEDIUM")])
def test_permissions_and_priority_have_strict_types(field, value):
    with pytest.raises(ToolError):
        replace(event(), **{field: value})


def test_snapshot_rejects_duplicate_ids_and_existing_overlaps():
    with pytest.raises(ToolError, match="unique"):
        calendar(event(), event(start="12:00", end="13:00"))
    with pytest.raises(ToolError, match="overlapping"):
        calendar(event(), event("other", "10:30", "11:30"))


def test_list_events_includes_spanning_events_and_excludes_touching_edges():
    whole = event("whole", "09:00", "12:00")
    later = event("later", "12:00", "13:00")
    assert list_events(calendar(whole, later), window("10:00", "11:00")) == (whole,)
    assert list_events(calendar(whole, later), window("12:00", "13:00")) == (later,)
    assert list_events(calendar(), window("10:00", "11:00")) == ()


def test_free_slots_respect_full_duration_window_and_adjacency():
    result = find_free_slots(calendar(event()), timedelta(hours=1), window("09:00", "12:00"))
    assert result == (window("09:00", "10:00"), window("11:00", "12:00"))


def test_free_slots_use_explicit_grid_and_result_limit():
    result = find_free_slots(calendar(), timedelta(minutes=30), window("09:00", "12:00"),
                             step=timedelta(minutes=20), limit=2)
    assert result == (window("09:00", "09:30"), window("09:20", "09:50"))


def test_free_slots_empty_is_a_normal_result():
    assert find_free_slots(calendar(event()), timedelta(hours=1), window("10:00", "11:00")) == ()
    assert find_free_slots(calendar(), timedelta(hours=2), window("10:00", "11:00")) == ()


@pytest.mark.parametrize("kwargs", [
    {"duration": timedelta(0)}, {"duration": timedelta(minutes=-1)},
    {"duration": True}, {"step": timedelta(0)}, {"limit": True},
    {"limit": 0}, {"max_checks": 0},
])
def test_search_rejects_invalid_parameters(kwargs):
    args = {"duration": timedelta(hours=1), "window": window("09:00", "12:00"), **kwargs}
    with pytest.raises(ToolError):
        find_free_slots(calendar(), **args)


def test_search_budget_does_not_masquerade_as_no_solution():
    with pytest.raises(ToolError, match="budget exhausted"):
        find_free_slots(calendar(event("all", "09:00", "15:00")), timedelta(hours=1),
                        window("09:00", "15:00"), max_checks=2)


def test_fixed_request_cannot_be_shifted_but_flexible_request_can():
    shifted = window("12:00", "13:00")
    assert "fixed_request_time_changed" in check_constraints(calendar(), proposal(placement=shifted)).violations
    assert check_constraints(calendar(), proposal(flexible=True, placement=shifted)).valid


@pytest.mark.parametrize("slot,violation", [
    (window("10:00", "10:30"), "request_duration_changed"),
    (window("14:30", "15:30"), "outside_request_window"),
])
def test_check_constraints_rejects_duration_and_window_violations(slot, violation):
    result = check_constraints(calendar(), proposal(flexible=True, placement=slot))
    assert not result.valid and violation in result.violations


def test_conflict_result_lists_every_overlapping_event():
    result = check_constraints(calendar(event("a", "10:00", "10:30"),
                                        event("b", "10:30", "11:00")), proposal())
    assert not result.valid and result.conflicts == ("a", "b", "new")


def test_new_event_id_must_be_unique():
    result = check_constraints(calendar(event("new", "12:00", "13:00")), proposal())
    assert "duplicate_event_id" in result.violations


def test_high_priority_occupant_can_move(valid_move):
    assert check_constraints(calendar(event(priority=Priority.HIGH)), valid_move).valid


def test_immovable_event_is_protected_even_for_high_request(valid_move):
    result = check_constraints(calendar(event(movable=False)), valid_move)
    assert not result.valid and "event_immovable" in result.violations


def test_explicit_alternatives_allow_movable_nonflexible_occupant(valid_move):
    assert check_constraints(calendar(event(flexible=False)), valid_move).valid


def test_flexible_does_not_invent_alternative_windows(valid_move):
    c = calendar(event(flexible=True, alternatives=()))
    assert "outside_alternative_windows" in check_constraints(c, valid_move).violations
    assert find_relocation_slots(c, proposal(), "busy") == ()


@pytest.mark.parametrize("target,violation", [
    (window("13:30", "14:30"), "outside_alternative_windows"),
    (window("11:00", "11:30"), "relocation_duration_changed"),
    (window("10:00", "11:00"), "relocation_unchanged"),
])
def test_relocation_must_fit_and_preserve_duration(target, violation):
    p = proposal(move=Relocation("busy", target))
    assert violation in check_constraints(calendar(event()), p).violations


def test_unknown_relocation_event_is_rejected():
    p = proposal(move=Relocation("missing", window("11:00", "12:00")))
    assert "unknown_relocation_event" in check_constraints(calendar(), p).violations


def test_proposal_cannot_contain_multiple_moves():
    with pytest.raises(ToolError, match="at most one"):
        proposal(move=[Relocation("a", window("11:00", "12:00")),
                       Relocation("b", window("12:00", "13:00"))])


def test_move_cannot_displace_a_second_event(valid_move):
    c = calendar(event(), event("protected", "11:00", "12:00", movable=False))
    assert "overlap" in check_constraints(c, valid_move).violations


def test_relocation_search_reserves_incoming_slot_and_deduplicates():
    e = event(alternatives=(window("09:00", "14:00"), window("11:00", "14:00")))
    c = calendar(e, event("protected", "12:00", "13:00", movable=False))
    slots = find_relocation_slots(c, proposal(), "busy", step=timedelta(hours=1))
    assert slots == (window("09:00", "10:00"), window("11:00", "12:00"), window("13:00", "14:00"))
    assert all(check_constraints(c, proposal(move=Relocation("busy", s))).valid for s in slots)


def test_relocation_search_cannot_solve_two_conflicts():
    c = calendar(event("a", "10:00", "10:30"), event("b", "10:30", "11:00"))
    assert find_relocation_slots(c, proposal(), "a") == ()


def test_relocation_search_rejects_unknown_and_preexisting_move(valid_move):
    with pytest.raises(ToolError, match="Unknown"):
        find_relocation_slots(calendar(), proposal(), "missing")
    with pytest.raises(ToolError, match="without a move"):
        find_relocation_slots(calendar(event()), valid_move, "busy")


def test_relocation_search_is_bounded():
    with pytest.raises(ToolError, match="budget exhausted"):
        find_relocation_slots(calendar(event()), proposal(), "busy", max_checks=1)


def test_relocation_search_limits_results_and_protects_immovable_events():
    assert find_relocation_slots(calendar(event()), proposal(), "busy", limit=1) == (window("11:00", "12:00"),)
    assert find_relocation_slots(calendar(event(movable=False)), proposal(), "busy") == ()


def test_read_only_tools_leave_input_unchanged(valid_move):
    c = calendar(event())
    before = c.events
    list_events(c, window("09:00", "15:00"))
    find_free_slots(c, timedelta(hours=1), window("09:00", "15:00"))
    check_constraints(c, valid_move)
    find_relocation_slots(c, proposal(), "busy")
    assert c.events == before and c.events[0].slot == window("10:00", "11:00")


@pytest.mark.parametrize("contents", ["not-json", "{}", '[{"id":"broken"}]'])
def test_store_rejects_malformed_data(tmp_path, contents):
    source = tmp_path / "bad.json"
    source.write_text(contents, encoding="utf-8")
    with pytest.raises(ToolError):
        CalendarStore(tmp_path, source_name="bad.json", copy_name="copy.json").load()


def test_store_rejects_missing_source_and_same_source_destination(tmp_path):
    with pytest.raises(ToolError):
        CalendarStore(tmp_path, source_name="missing", copy_name="copy").load()
    with pytest.raises(ToolError, match="different files"):
        CalendarStore(tmp_path, source_name="same", copy_name="same")


@pytest.mark.parametrize("token", ["", "forged", None])
def test_unapproved_writes_do_nothing(model_store, valid_move, token):
    before = model_store.source_path.read_bytes()
    with pytest.raises(ToolError, match="approval required"):
        apply_change(model_store, valid_move, token, ApprovalGate())
    assert model_store.source_path.read_bytes() == before
    assert not model_store.copy_path.exists()


def test_cannot_approve_an_invalid_proposal(model_store):
    with pytest.raises(ToolError, match="invalid proposal"):
        ApprovalGate().approve(model_store, proposal())
    assert not model_store.copy_path.exists()


def test_atomic_add_and_move_only_changes_the_copy(model_store, valid_move):
    gate = ApprovalGate()
    before = model_store.source_path.read_bytes()
    token = gate.approve(model_store, valid_move)
    updated = apply_change(model_store, valid_move, token, gate)
    saved = {e.id: e for e in model_store.load().events}
    assert saved["new"].slot == window("10:00", "11:00")
    assert saved["busy"].slot == window("11:00", "12:00")
    assert model_store.load() == updated
    assert model_store.source_path.read_bytes() == before
    assert not list(model_store.copy_path.parent.glob("*.lock"))
    assert not list(model_store.copy_path.parent.glob(".calendar-*.tmp"))
    with pytest.raises(ToolError, match="approval required"):
        apply_change(model_store, valid_move, token, gate)


def test_add_without_relocation_is_supported(model_store):
    gate = ApprovalGate()
    p = proposal(flexible=True, placement=window("12:00", "13:00"))
    token = gate.approve(model_store, p)
    result = apply_change(model_store, p, token, gate)
    assert len(result.events) == 2
    assert next(e for e in result.events if e.id == "busy").slot == window("10:00", "11:00")


@pytest.mark.parametrize("change", ["placement", "move", "title", "permission"])
def test_approval_is_bound_to_every_part_of_proposal(model_store, valid_move, change):
    gate = ApprovalGate()
    token = gate.approve(model_store, valid_move)
    if change == "placement":
        altered = replace(valid_move, placement=window("12:00", "13:00"))
    elif change == "move":
        altered = replace(valid_move, relocation=Relocation("busy", window("12:00", "13:00")))
    elif change == "title":
        altered = replace(valid_move, request=replace(valid_move.request, title="Changed title"))
    else:
        altered = replace(valid_move, request=replace(valid_move.request, movable=False))
    with pytest.raises(ToolError, match="does not match"):
        apply_change(model_store, altered, token, gate)
    assert not model_store.copy_path.exists()


def test_approval_is_scoped_to_this_store(model_store, valid_move, tmp_path):
    gate = ApprovalGate()
    token = gate.approve(model_store, valid_move)
    other = CalendarStore(tmp_path, source_name="source.json", copy_name="other-copy.json")
    with pytest.raises(ToolError, match="does not match"):
        apply_change(other, valid_move, token, gate)
    assert not other.copy_path.exists()


@pytest.mark.parametrize("active_copy", [False, True])
def test_calendar_edit_invalidates_approval(model_store, valid_move, active_copy):
    if active_copy:
        model_store.copy_path.write_bytes(model_store.source_path.read_bytes())
    gate = ApprovalGate()
    token = gate.approve(model_store, valid_move)
    # Even a title change matters: the reviewer approved a different snapshot.
    write_source(model_store.copy_path if active_copy else model_store.source_path,
                 [replace(event(), title="Edited after approval")])
    with pytest.raises(ToolError, match="stale"):
        apply_change(model_store, valid_move, token, gate)


@pytest.mark.parametrize("existing_copy", [False, True])
def test_failed_atomic_replace_preserves_files_and_cleans_up(model_store, valid_move, monkeypatch, existing_copy):
    if existing_copy:
        model_store.copy_path.write_bytes(model_store.source_path.read_bytes())
    source_before = model_store.source_path.read_bytes()
    copy_before = model_store.copy_path.read_bytes() if existing_copy else None
    gate = ApprovalGate()
    token = gate.approve(model_store, valid_move)

    def fail_replace(*args):
        raise OSError("simulated disk failure")

    # Inject the failure precisely at the commit point, after temp-file creation.
    with monkeypatch.context() as patch:
        patch.setattr("agent.tools.os.replace", fail_replace)
        with pytest.raises(ToolError, match="Atomic write failed"):
            apply_change(model_store, valid_move, token, gate)
    assert model_store.source_path.read_bytes() == source_before
    assert (model_store.copy_path.read_bytes() if model_store.copy_path.exists() else None) == copy_before
    assert not list(model_store.copy_path.parent.glob(".calendar-*.tmp"))
    assert not list(model_store.copy_path.parent.glob("*.lock"))
    # No automatic retry occurred. An explicit retry can use the unspent token.
    assert len(apply_change(model_store, valid_move, token, gate).events) == 2


def test_existing_writer_lock_fails_without_touching_it(model_store, valid_move):
    gate = ApprovalGate()
    token = gate.approve(model_store, valid_move)
    lock = model_store.copy_path.with_name(model_store.copy_path.name + ".lock")
    lock.write_text("another writer", encoding="utf-8")
    with pytest.raises(ToolError, match="write lock"):
        apply_change(model_store, valid_move, token, gate)
    assert lock.read_text(encoding="utf-8") == "another writer"
    assert not model_store.copy_path.exists()


# PART 2: policy, filesystem boundary, and JSON adapters.
# api_store uses the default calendar.json / calendar_working.json names.

def at(clock, day="2026-11-10", offset="+00:00"):
    return datetime.fromisoformat(f"{day}T{clock}:00{offset}")


def api_window(a, b, **kwargs):
    return TimeWindow(at(a, **kwargs), at(b, **kwargs))


def window_json(a="10:00", b="11:00"):
    return {"start": at(a).isoformat(), "end": at(b).isoformat()}


def proposal_json(*, move=True):
    value = {"request": {"id": "new", "title": "Synthetic advisor meeting", "duration_minutes": 60,
                         "preferred_start": at("10:00").isoformat(), "window": window_json("09:00", "17:00"),
                         "priority": "HIGH", "movable": True, "time_flexible": False},
             "placement": window_json()}
    if move:
        value["relocation"] = {"event_id": "busy", "target": window_json("11:00", "12:00")}
    return value


@pytest.fixture
def api_store(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    records = [{"id": "busy", "title": "Synthetic research", **window_json(), "priority": "HIGH",
                "movable": True, "time_flexible": True,
                "alternative_windows": [window_json("11:00", "15:00")]}]
    (root / "calendar.json").write_text(json.dumps(records), encoding="utf-8")
    (root / "policy.json").write_text(json.dumps(SchedulingPolicy().to_dict()), encoding="utf-8")
    return CalendarStore(root)


def save_policy(api_store, policy):
    api_store.policy_path.write_text(json.dumps(policy.to_dict()), encoding="utf-8")


def test_policy_roundtrip_and_day_boundary():
    policy = SchedulingPolicy(working_start="10:00", working_end="16:00")
    assert SchedulingPolicy.from_dict(policy.to_dict()) == policy
    assert policy.slot_violations(at("10:00"), at("16:00")) == []
    assert "outside_working_hours" in policy.slot_violations(at("09:59"), at("11:00"))
    assert "outside_working_hours" in policy.slot_violations(at("15:30"), at("16:01"))
    assert "outside_working_hours" in policy.slot_violations(at("10:00", day="2026-11-14"), at("11:00", day="2026-11-14"))


@pytest.mark.parametrize("day,utc_start,utc_end", [
    ("2026-07-07", "14:00", "15:00"),  # Summer: New York is UTC-4.
    ("2026-11-10", "15:00", "16:00"),  # Winter: New York is UTC-5.
])
def test_working_hours_use_timezone_and_dst(day, utc_start, utc_end):
    policy = SchedulingPolicy(timezone_name="America/New_York", working_start="10:00", working_end="11:00")
    assert policy.slot_violations(at(utc_start, day), at(utc_end, day)) == []
    assert "outside_working_hours" in policy.slot_violations(at(utc_start, day) - timedelta(minutes=1), at(utc_end, day))


@pytest.mark.parametrize("changes", [
    {"timezone_name": "Unknown/Nowhere"}, {"working_start": "17:00"},
    {"working_end": "25:00"}, {"weekdays": ()}, {"weekdays": (True,)},
    {"weekdays": (0, 0)}, {"min_duration_minutes": 500}, {"max_candidates": True},
    {"max_range_days": 0}, {"step_minutes": 0}, {"max_search_checks": -1},
    {"protected_blocks": ((at("12:00"), at("11:00")),)},
])
def test_invalid_policy_is_rejected(changes):
    with pytest.raises(ToolError) as exc:
        replace(SchedulingPolicy(), **changes)
    assert exc.value.code == "invalid_policy"


def test_malformed_policy_never_silently_discards_a_rule(api_store):
    value = SchedulingPolicy().to_dict()
    value["unknown_rule"] = True
    api_store.policy_path.write_text(json.dumps(value), encoding="utf-8")
    assert call_tool(api_store, "list_events", {"window": window_json()})["error"]["code"] == "invalid_policy"


def test_protected_block_overlap_and_touching_edges():
    policy = SchedulingPolicy(protected_blocks=((at("12:00"), at("13:00")),))
    assert policy.slot_violations(at("11:00"), at("12:00")) == []
    assert policy.slot_violations(at("13:00"), at("14:00")) == []
    assert "protected_block" in policy.slot_violations(at("11:30"), at("12:30"))
    assert find_free_slots(CalendarSnapshot(()), timedelta(hours=1), api_window("11:00", "14:00"),
                           policy=policy) == (api_window("11:00", "12:00"), api_window("13:00", "14:00"))


def test_validation_checks_policy_for_both_new_and_moved_slots(api_store):
    calendar = api_store.load()
    proposal = proposal_from_dict(proposal_json())
    protected_move = SchedulingPolicy(protected_blocks=((at("11:00"), at("12:00")),))
    result = check_constraints(calendar, proposal, policy=protected_move)
    assert not result.valid and "protected_block" in result.violations
    protected_new = SchedulingPolicy(protected_blocks=((at("10:00"), at("11:00")),))
    assert "protected_block" in check_constraints(calendar, proposal, policy=protected_new).violations
    targets = find_relocation_slots(calendar, replace(proposal, relocation=None), "busy", policy=protected_move)
    assert targets and all(w.start >= at("12:00") for w in targets)


def test_policy_change_invalidates_approval_without_writes(api_store):
    gate, proposal = ApprovalGate(), proposal_from_dict(proposal_json())
    token = gate.approve(api_store, proposal)
    before = api_store.source_path.read_bytes()
    save_policy(api_store, SchedulingPolicy(protected_blocks=((at("11:00"), at("12:00")),)))
    with pytest.raises(ToolError) as exc:
        apply_change(api_store, proposal, token, gate)
    assert exc.value.code == "stale_approval"
    assert api_store.source_path.read_bytes() == before and not api_store.copy_path.exists()


def test_policy_change_with_same_feasibility_still_requires_new_approval(api_store):
    gate, proposal = ApprovalGate(), proposal_from_dict(proposal_json())
    token = gate.approve(api_store, proposal)
    save_policy(api_store, SchedulingPolicy(max_candidates=3))
    with pytest.raises(ToolError) as exc:
        apply_change(api_store, proposal, token, gate)
    assert exc.value.code == "stale_approval"


@pytest.mark.parametrize("name", ["../outside.json", "sub/../../outside.json", "C:/outside.json", "C:outside.json", "."])
def test_path_escape_is_rejected(api_store, name):
    with pytest.raises(ToolError) as exc:
        resolve_data_path(api_store.data_dir, name)
    assert exc.value.code == "path_outside_data"


def test_configured_store_cannot_select_an_outside_file(api_store):
    with pytest.raises(ToolError) as exc:
        CalendarStore(api_store.data_dir, source_name="../secret.json")
    assert exc.value.code == "path_outside_data"
    with pytest.raises(ToolError):
        CalendarStore(api_store.data_dir, copy_name="policy.json")


def test_symlink_escape_is_rejected_when_os_permits_symlinks(api_store, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = api_store.data_dir / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"OS disallows creating symlinks: {exc}")
    with pytest.raises(ToolError) as exc:
        resolve_data_path(api_store.data_dir, "escape/file.json")
    assert exc.value.code == "path_outside_data"


def test_hardlinked_source_cannot_be_used_as_copy(api_store):
    target = api_store.data_dir / "linked.json"
    try:
        os.link(api_store.source_path, target)
    except OSError as exc:
        pytest.skip(f"Filesystem disallows hardlinks: {exc}")
    with pytest.raises(ToolError) as exc:
        CalendarStore(api_store.data_dir, copy_name="linked.json")
    assert exc.value.code == "invalid_store"


def test_search_configuration_changes_grid_limits_and_duration_bounds(api_store):
    policy = SchedulingPolicy(step_minutes=30, max_candidates=2, min_duration_minutes=30,
                              max_duration_minutes=60, max_range_days=1)
    save_policy(api_store, policy)
    result = call_tool(api_store, "find_free_slots", {"duration_minutes": 30, "window": window_json("11:00", "14:00")})
    assert result["ok"] and result["data"] == {"slots": [window_json("11:00", "11:30"), window_json("11:30", "12:00")], "step_minutes": 30}
    for duration in (5, 61):
        result = call_tool(api_store, "find_free_slots", {"duration_minutes": duration, "window": window_json("11:00", "14:00")})
        assert result["error"]["code"] == "invalid_duration"
    with pytest.raises(ToolError) as exc:
        list_events(api_store.load(), TimeWindow(at("10:00"), at("10:00") + timedelta(days=2)), policy=policy)
    assert exc.value.code == "range_too_wide"


def test_callers_cannot_raise_search_caps_or_pass_paths(api_store):
    with pytest.raises(ToolError) as exc:
        find_free_slots(api_store.load(), timedelta(hours=1), api_window("11:00", "14:00"), limit=6)
    assert exc.value.code == "invalid_search_limit"
    result = call_tool(api_store, "list_events", {"window": window_json(), "path": "../secret"})
    assert result["error"]["code"] == "bad_arguments"


def test_budget_exhaustion_is_a_coded_error_not_empty_slots(api_store):
    save_policy(api_store, SchedulingPolicy(max_search_checks=1))
    result = call_tool(api_store, "find_free_slots", {"duration_minutes": 60, "window": window_json("10:00", "12:00")})
    assert result["ok"] is False and result["error"]["code"] == "search_budget_exhausted"


def test_json_read_tools_and_invalid_proposal_are_serializable(api_store):
    listed = call_tool(api_store, "list_events", {"window": window_json()})
    assert listed["ok"] and listed["data"]["count"] == 1
    assert listed["data"]["events"][0]["id"] == "busy"
    checked = call_tool(api_store, "check_constraints", {"proposal": proposal_json(move=False)})
    assert checked["ok"] and checked["data"]["valid"] is False
    assert "overlap" in checked["data"]["violations"]
    moved = call_tool(api_store, "find_relocation_slots", {"proposal": proposal_json(move=False), "event_id": "busy"})
    assert moved["ok"] and moved["data"]["slots"][0] == window_json("11:00", "12:00")
    json.dumps([listed, checked, moved])


@pytest.mark.parametrize("name,args,code", [
    ("delete_everything", {}, "unknown_tool"),
    ("apply_change", {}, "write_tool_not_exposed"),
    ("list_events", [], "bad_arguments"),
    ("list_events", {"window": {"start": "not a date", "end": "bad"}}, "bad_datetime"),
    ("list_events", {"window": {"start": "2026-11-10T10:00", "end": "2026-11-10T11:00"}}, "bad_datetime"),
    ("find_free_slots", {"duration_minutes": True, "window": window_json()}, "invalid_duration"),
])
def test_adapter_rejects_bad_arguments(api_store, name, args, code):
    result = call_tool(api_store, name, args)
    assert result["ok"] is False and result["error"]["code"] == code


@pytest.mark.parametrize("change", ["boolean", "unknown_field", "second_move", "duration"])
def test_proposal_json_is_strict(api_store, change):
    value = proposal_json()
    if change == "boolean":
        value["request"]["movable"] = "false"
    elif change == "unknown_field":
        value["request"]["ignore_rules"] = True
    elif change == "second_move":
        value["relocation"] = [value["relocation"], value["relocation"]]
    else:
        value["request"]["duration_minutes"] = "60"
    assert call_tool(api_store, "check_constraints", {"proposal": value})["ok"] is False


def test_json_write_requires_scoped_approval_and_does_not_expose_issuance(api_store):
    gate, value = ApprovalGate(), proposal_json()
    refused = apply_change_json(api_store, {"proposal": value, "approval_token": "forged"}, gate)
    assert refused["error"]["code"] == "approval_required"
    token = gate.approve(api_store, proposal_from_dict(value))  # Simulated trusted human adapter.
    before = api_store.source_path.read_bytes()
    result = apply_change_json(api_store, {"proposal": value, "approval_token": token}, gate)
    assert result["ok"] and {e["id"] for e in result["data"]["events"]} == {"busy", "new"}
    assert api_store.source_path.read_bytes() == before
    assert apply_change_json(api_store, {"proposal": value, "approval_token": token}, gate)["error"]["code"] == "approval_required"


def test_missing_policy_and_calendar_have_stable_errors(api_store):
    api_store.policy_path.unlink()
    assert call_tool(api_store, "list_events", {"window": window_json()})["error"]["code"] == "data_missing"
    api_store.source_path.unlink()
    with pytest.raises(ToolError) as exc:
        api_store.load()
    assert exc.value.code == "data_missing"


def test_duration_boundaries_and_oversized_range_are_checked(api_store):
    policy = SchedulingPolicy()
    assert find_free_slots(CalendarSnapshot(()), timedelta(minutes=5), api_window("09:00", "09:05"), policy=policy)
    assert find_free_slots(CalendarSnapshot(()), timedelta(minutes=480), api_window("09:00", "17:00"), policy=policy)
    long_window = TimeWindow(at("09:00"), at("09:00") + timedelta(days=32))
    for fn in (lambda: list_events(api_store.load(), long_window),
               lambda: find_free_slots(api_store.load(), timedelta(hours=1), long_window)):
        with pytest.raises(ToolError) as exc:
            fn()
        assert exc.value.code == "range_too_wide"


def test_json_validation_rejects_policy_duration_and_hours(api_store):
    value = proposal_json()
    save_policy(api_store, SchedulingPolicy(working_start="12:00", min_duration_minutes=90))
    result = call_tool(api_store, "check_constraints", {"proposal": value})
    assert result["ok"] and not result["data"]["valid"]
    assert {"invalid_duration", "outside_working_hours"} <= set(result["data"]["violations"])


def test_policy_update_during_temp_write_is_detected(api_store, monkeypatch):
    import agent.tools as tools
    gate, proposal = ApprovalGate(), proposal_from_dict(proposal_json())
    token = gate.approve(api_store, proposal)
    real_fsync = tools.os.fsync

    def edit_after_flush(fd):
        real_fsync(fd)
        save_policy(api_store, SchedulingPolicy(max_candidates=3))

    monkeypatch.setattr(tools.os, "fsync", edit_after_flush)
    with pytest.raises(ToolError) as exc:
        apply_change(api_store, proposal, token, gate)
    assert exc.value.code == "stale_calendar"
    assert not api_store.copy_path.exists()
    assert not list(api_store.data_dir.glob(".calendar-*.tmp"))
    assert not list(api_store.data_dir.glob("*.lock"))


def test_relocation_search_horizon_is_bounded(api_store):
    current = api_store.load().events[0]
    huge = TimeWindow(at("11:00"), at("11:00") + timedelta(days=32))
    calendar = CalendarSnapshot((replace(current, alternative_windows=(huge,)),))
    with pytest.raises(ToolError) as exc:
        find_relocation_slots(calendar, proposal_from_dict(proposal_json(move=False)), "busy")
    assert exc.value.code == "range_too_wide"
