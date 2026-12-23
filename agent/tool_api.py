"""JSON adapters for controller integrations; model calls live in agent/llm.py.

Keep JSON parsing at the boundary and typed objects inside the scheduler.
Read tools are allowlisted. Writes have a separate, trusted approval-controlled
entry point: an LLM cannot pass a tool name to the dispatcher to perform a write.
"""

from datetime import timedelta

from agent.errors import ToolError
from agent.tools import (
    ApprovalGate, CalendarStore, _event_dict, _fields, _parse_window, _window_dict,
    apply_change, check_constraints, find_free_slots, find_relocation_slots,
    list_events, proposal_from_dict,
)


def _failure(exc):
    return {"ok": False, "error": exc.to_dict()}


def call_tool(store: CalendarStore, name: str, arguments: dict) -> dict:
    """Return a JSON-compatible success or stable coded failure.

    Invalid scheduling proposals are successful constraint-check results with
    valid=false. Malformed arguments and operational failures use ok=false.
    No JSON argument can override policy limits or select filesystem paths.
    """
    try:
        if name == "apply_change":
            raise ToolError("Writes require the approval-controlled adapter", code="write_tool_not_exposed")
        if name not in ("list_events", "find_free_slots", "check_constraints", "find_relocation_slots"):
            raise ToolError("Unknown tool", code="unknown_tool")
        if name == "list_events":
            _fields(arguments, {"window"})
            window = _parse_window(arguments["window"])
        elif name == "find_free_slots":
            _fields(arguments, {"duration_minutes", "window"})
            duration = arguments["duration_minutes"]
            if type(duration) is not int or not 0 < duration <= 1440 * 366:
                raise ToolError("duration_minutes must be a positive bounded integer", code="invalid_duration")
            window = _parse_window(arguments["window"])
        elif name == "check_constraints":
            _fields(arguments, {"proposal"})
            proposal = proposal_from_dict(arguments["proposal"])
        else:
            _fields(arguments, {"proposal", "event_id"})
            proposal = proposal_from_dict(arguments["proposal"])
            if not isinstance(arguments["event_id"], str) or not arguments["event_id"].strip():
                raise ToolError("event_id must be nonempty text", code="bad_arguments")

        # Every adapter loads the SAME trusted policy used at approval/commit.
        calendar, policy = store.load(), store.load_policy()
        if name == "list_events":
            events = list_events(calendar, window, policy=policy)
            data = {"events": [_event_dict(e) for e in events], "count": len(events)}
        elif name == "find_free_slots":
            slots = find_free_slots(calendar, timedelta(minutes=duration), window, policy=policy)
            data = {"slots": [_window_dict(w) for w in slots], "step_minutes": policy.step_minutes}
        elif name == "check_constraints":
            result = check_constraints(calendar, proposal, policy=policy)
            data = {"valid": result.valid, "violations": list(result.violations), "conflicts": list(result.conflicts)}
        else:
            slots = find_relocation_slots(calendar, proposal, arguments["event_id"], policy=policy)
            data = {"slots": [_window_dict(w) for w in slots], "step_minutes": policy.step_minutes}
        return {"ok": True, "data": data}
    except ToolError as exc:
        return _failure(exc)


def apply_change_json(store: CalendarStore, arguments: dict, approvals: ApprovalGate) -> dict:
    """Only the trusted FSM's authorized-write state should call this adapter."""
    try:
        _fields(arguments, {"proposal", "approval_token"})
        proposal = proposal_from_dict(arguments["proposal"])
        updated = apply_change(store, proposal, arguments["approval_token"], approvals)
        return {"ok": True, "data": {"events": [_event_dict(e) for e in updated.events]}}
    except ToolError as exc:
        return _failure(exc)
