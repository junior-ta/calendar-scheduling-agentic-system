"""Bounded agent orchestration: models suggest, tools verify, FSM authorizes.

The sole demo is a new booking requiring one relocation. The controller also
handles free bookings, rejected candidates, denials, malformed model output and
safe termination. Candidate generation and the finite ranking plan happen once.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Callable

from agent.audit import RunLog
from agent.errors import ToolError
from agent.llm import Model
from agent.policy import SchedulingPolicy
from agent.tools import (
    ApprovalGate, CalendarSnapshot, CalendarStore, MeetingRequest, Proposal,
    Relocation, TimeWindow, _fields, _iso, _overlaps, _snapshot_digest, _window_dict,
    apply_change, check_constraints, find_free_slots, find_relocation_slots,
    list_events, proposal_from_dict,
)
from agent.workflow import Budgets, State, Workflow


def proposal_json(proposal: Proposal) -> dict:
    """Public proposal shape used by the JSON adapters and the audit log."""
    request = proposal.request
    return {"request": {"id": request.id, "title": request.title,
                        "duration_minutes": int(request.duration.total_seconds() // 60),
                        "preferred_start": request.preferred_start.isoformat(), "window": _window_dict(request.window),
                        "priority": request.priority.value, "movable": request.movable,
                        "time_flexible": request.time_flexible},
            "placement": _window_dict(proposal.placement),
            "relocation": None if proposal.relocation is None else {
                "event_id": proposal.relocation.event_id, "target": _window_dict(proposal.relocation.target)}}


@dataclass(frozen=True)
class Candidate:
    id: str
    proposal: Proposal


@dataclass(frozen=True)
class RunResult:
    terminal: str
    message: str
    calendar_changed: bool
    run_id: str
    log_path: str
    summary_path: str
    path: tuple[str, ...]
    counters: dict
    proposal: dict | None = None
    error_code: str | None = None


class Agent:
    def __init__(self, store: CalendarStore, model: Model, approver: Callable[[Proposal], str] | None = None, *,
                 log_dir: str | Path = "runs", observer: Callable[[str], None] = print,
                 budgets: Budgets | None = None,
                 review_with_snapshot: Callable[[Proposal, CalendarSnapshot, SchedulingPolicy], str] | None = None):
        self.store, self.model, self.approver = store, model, approver
        self.review_with_snapshot = review_with_snapshot
        self.observer = observer
        self.workflow = Workflow(budgets or Budgets())
        self.log = RunLog(log_dir)
        self.gate = ApprovalGate()
        self.committed = False
        self.current_proposal: Proposal | None = None

    def _event(self, kind: str, **details) -> None:
        self.log.event(kind, self.workflow.state.value, **details)

    def _move(self, state: State) -> None:
        self.workflow.move(state)
        self._event("state")
        self.observer(f"[{state.value}]")

    def _tool(self, name: str, function: Callable, *, arguments: dict):
        self._event("tool_call", tool=name, arguments=arguments)
        self.observer(f"  Tool: {name}")
        started = perf_counter()
        try:
            result = function()
        except ToolError as exc:
            self._event("tool_error", tool=name, error=exc.to_dict(), elapsed_ms=round((perf_counter() - started) * 1000, 2))
            raise
        self._event("tool_result", tool=name, result=result, elapsed_ms=round((perf_counter() - started) * 1000, 2))
        if hasattr(result, "valid"):
            self.observer(f"    -> valid={result.valid}; violations={list(result.violations)}")
        elif isinstance(result, tuple):
            self.observer(f"    -> {len(result)} result(s)")
        return result

    def _model(self, task: str, payload: dict) -> dict:
        self.workflow.model_call()
        self._event("llm_call", task=task, model=self.model.model_name, call=self.workflow.llm_calls)
        self.observer(f"  Model task: {task} ({self.model.model_name})")
        started = perf_counter()
        try:
            result = self.model.complete_json(task, payload)
        except ToolError as exc:
            self._event("llm_error", task=task, error=exc.to_dict(), elapsed_ms=round((perf_counter() - started) * 1000, 2))
            raise
        # Do not record arbitrary model prose, reasoning, or credentials.
        self._event("llm_response_received", task=task, elapsed_ms=round((perf_counter() - started) * 1000, 2),
                    usage=getattr(self.model, "last_usage", None), cost=None)
        return result

    def _finish(self, state: State, message: str, error_code: str | None = None) -> RunResult:
        self._move(state)
        counters = {name: getattr(self.workflow, name) for name in
                    ("parse_retries", "candidate_attempts", "human_denials", "llm_calls")}
        result = RunResult(state.value, message, self.committed, self.log.run_id,
                           str(self.log.path), str(self.log.summary_path), tuple(self.workflow.path), counters,
                           None if self.current_proposal is None else proposal_json(self.current_proposal), error_code)
        self._event("outcome", terminal=state.value, message=message, calendar_changed=self.committed,
                    counters=counters, error_code=error_code)
        self.log.summary(result.__dict__)
        return result

    def _decode_request(self, value: dict) -> tuple[MeetingRequest | None, list[str]]:
        if not isinstance(value, dict):
            raise ToolError("Parse output must be an object", code="bad_llm_json")
        if value.get("status") == "incomplete":
            _fields(value, {"status", "missing"})
            missing = value["missing"]
            if not isinstance(missing, list) or not missing or any(not isinstance(v, str) or not v.strip() for v in missing):
                raise ToolError("Missing fields must be a nonempty list of names", code="bad_llm_json")
            return None, missing
        _fields(value, {"status", "request"})
        if value["status"] != "ready" or not isinstance(value["request"], dict):
            raise ToolError("Invalid parse status/request", code="bad_llm_json")
        request = value["request"]
        required = {"title", "duration_minutes", "preferred_start", "window", "priority", "movable", "time_flexible"}
        missing = sorted(required - request.keys())
        if missing:
            return None, missing
        _fields(request, required)
        minutes = request["duration_minutes"]
        if type(minutes) is not int or not 0 < minutes <= 1440 * 366:
            raise ToolError("Invalid duration_minutes", code="invalid_duration")
        start = _iso(request["preferred_start"])
        placement = TimeWindow(start, start + timedelta(minutes=minutes))
        # Event ids are generated by code, never selected by model output.
        structured = {**request, "id": "new-" + self.log.run_id}
        return proposal_from_dict({"request": structured, "placement": _window_dict(placement)}).request, []

    def _generate(self, calendar: CalendarSnapshot, policy, request: MeetingRequest) -> list[Candidate]:
        self._tool("list_events", lambda: list_events(calendar, request.window, policy=policy),
                   arguments={"window": _window_dict(request.window)})
        free = self._tool("find_free_slots", lambda: find_free_slots(calendar, request.duration, request.window, policy=policy),
                          arguments={"duration_minutes": int(request.duration.total_seconds() // 60),
                                     "window": _window_dict(request.window)})
        preferred = TimeWindow(request.preferred_start, request.preferred_start + request.duration)
        placements = [preferred]
        if request.time_flexible:
            placements.extend(free)
            # Consider a bounded prefix of occupied grid slots for relocations.
            # This is a finite search, not a claim that every possible slot was tried.
            start = request.window.start
            for _ in range(policy.max_candidates):
                if start + request.duration > request.window.end:
                    break
                placements.append(TimeWindow(start, start + request.duration))
                start += timedelta(minutes=policy.step_minutes)
        candidates: list[Candidate] = []
        seen: set[str] = set()

        def add(proposal):
            from json import dumps
            key = dumps(proposal_json(proposal), sort_keys=True)
            if key not in seen and len(candidates) < self.workflow.budgets.candidate_attempts:
                seen.add(key)
                candidates.append(Candidate(f"c{len(candidates) + 1:02d}", proposal))

        for placement in dict.fromkeys(placements):
            if len(candidates) >= self.workflow.budgets.candidate_attempts:
                break
            base = Proposal(request, placement)
            checked = self._tool("check_constraints", lambda: check_constraints(calendar, base, policy=policy),
                                 arguments={"proposal": proposal_json(base)})
            if checked.valid:
                add(base)
                continue
            occupants = [e for e in calendar.events if _overlaps(e.slot, placement)]
            if set(checked.violations) != {"overlap"} or len(occupants) != 1 or not occupants[0].movable:
                continue
            event = occupants[0]
            targets = self._tool("find_relocation_slots", lambda: find_relocation_slots(calendar, base, event.id, policy=policy),
                                 arguments={"proposal": proposal_json(base), "event_id": event.id})
            for target in targets:
                add(replace(base, relocation=Relocation(event.id, target)))
        return candidates

    def run(self, user_request: str) -> RunResult:
        if self.workflow.state != State.IDLE:
            raise ToolError("Create a new Agent for each run", code="agent_already_used")
        try:
            self._event("run_started", request=user_request, model=self.model.model_name,
                        budgets=self.workflow.budgets)
            if not isinstance(user_request, str) or not user_request.strip() or len(user_request) > 10000:
                raise ToolError("Request must contain 1–10,000 characters", code="bad_arguments")
            policy = self.store.load_policy()
            feedback = None
            while True:
                self._move(State.PARSE)
                try:
                    value = self._model("parse", {"user_request": user_request, "timezone": policy.timezone_name,
                                                   "reference_date": datetime.now(policy.tz).date().isoformat(),
                                                   "validation_feedback": feedback})
                except ToolError as exc:
                    if exc.code != "bad_llm_json":
                        raise
                    value = None
                self._move(State.VALIDATE_REQUEST)
                if value == {"status": "out_of_scope"}:
                    return self._finish(State.MINIMUM, "I can only book one meeting on the synthetic calendar.",
                                        "out_of_scope")
                try:
                    request, missing = self._decode_request(value)
                except (ToolError, OverflowError) as exc:
                    feedback = exc.code if isinstance(exc, ToolError) else "bad_datetime"
                    self._event("parse_rejected", code=feedback)
                    if self.workflow.retry_parse():
                        continue
                    return self._finish(State.PARSE_FAILED, f"Parsing failed after {self.workflow.budgets.parse_retries} retries.", feedback)
                if missing:
                    return self._finish(State.DETAILS_INCOMPLETE, "Please supply: " + ", ".join(missing))
                self._event("request_validated", request=request)
                break

            self._move(State.LOAD_CALENDAR)
            calendar = self._tool("load_calendar", self.store.load, arguments={})
            self._event("snapshot", calendar_fingerprint=_snapshot_digest(calendar), policy=policy.to_dict())
            self._move(State.GENERATE_CANDIDATES)
            candidates = self._generate(calendar, policy, request)
            self._event("candidates_generated", candidates=[{"id": c.id, "proposal": proposal_json(c.proposal)} for c in candidates])
            self.observer(f"  Python found {len(candidates)} feasible candidate(s).")
            if not candidates:
                return self._finish(State.ABSTAIN, "No feasible candidate found within the configured search.")
            if len(candidates) == 1:
                # No preference decision exists with one feasible option.
                # This is deterministic selection, not a fake model response
                # or a fallback after a model error. All checks still follow.
                ranked = {"candidate_ids": [candidates[0].id]}
                self._event("ranking_not_needed", reason="single_feasible_candidate", candidate_ids=ranked["candidate_ids"])
                self.observer("  One feasible candidate; no ranking call needed.")
            else:
                ranked = self._model("rank", {"user_request": user_request,
                                           "candidates": [{"id": c.id, "proposal": proposal_json(c.proposal)} for c in candidates],
                                           "affected_events": [
                                               {"id": e.id, "title": e.title, "priority": e.priority.value,
                                                "current_slot": _window_dict(e.slot)}
                                               for e in calendar.events if any(
                                                   c.proposal.relocation is not None
                                                   and c.proposal.relocation.event_id == e.id for c in candidates)]})
            self._move(State.VALIDATE_PLAN)
            _fields(ranked, {"candidate_ids"})
            ids = ranked["candidate_ids"]
            by_id = {c.id: c for c in candidates}
            if (not isinstance(ids, list) or any(not isinstance(i, str) for i in ids)
                    or len(ids) > self.workflow.budgets.candidate_attempts
                    or len(ids) != len(by_id) or len(set(ids)) != len(ids) or set(ids) != set(by_id)):
                # Log only the bounded ids/type, never arbitrary model prose.
                received = [str(i)[:100] for i in ids[:9]] if isinstance(ids, list) else type(ids).__name__
                self._event("plan_rejected", expected_candidate_ids=list(by_id),
                            returned_candidate_ids=received)
                raise ToolError("Ranked plan must contain every permitted candidate id exactly once; "
                                f"expected {list(by_id)!r}, received {received!r}", code="invalid_plan")
            self._event("plan_validated", candidate_ids=ids)
            for candidate_id in ids:
                self._move(State.SELECT_CANDIDATE)
                if not self.workflow.next_candidate():
                    return self._finish(State.ABSTAIN, "Eight-candidate attempt budget exhausted.")
                selected = by_id[candidate_id].proposal
                self.current_proposal = selected
                self._event("candidate_selected", candidate_id=candidate_id, attempt=self.workflow.candidate_attempts)
                self._move(State.CHECK_CONSTRAINTS)
                base = replace(selected, relocation=None)
                checked = self._tool("check_constraints", lambda: check_constraints(calendar, base, policy=policy),
                                     arguments={"proposal": proposal_json(base)})
                if selected.relocation is not None:
                    self.observer("  Requested slot is occupied; validating one allowed relocation.")
                    self._move(State.EVALUATE_MOVE)
                    checked = self._tool("check_constraints", lambda: check_constraints(calendar, selected, policy=policy),
                                         arguments={"proposal": proposal_json(selected)})
                if not checked.valid:
                    self._event("candidate_rejected", violations=checked.violations)
                    continue
                # A feasible preview is partial service. It has no write authority.
                self._move(State.PARTIAL)
                self._move(State.HUMAN_APPROVAL)
                self._display(selected, calendar, policy)
                decision = "cancel"
                if self.review_with_snapshot is not None:
                    decision = self.review_with_snapshot(selected, calendar, policy)
                elif self.approver is not None:
                    decision = self.approver(selected)
                # Only exact adapter decisions can grant authority. Arbitrary
                # model output, dictionaries, and truthy strings fail closed.
                if decision not in ("approve", "reject", "cancel"):
                    decision = "cancel"
                self._event("human_decision", decision=decision, candidate_id=candidate_id)
                if decision == "cancel":
                    return self._finish(State.ABSTAIN, "Cancelled; no calendar change was applied.")
                if decision == "reject":
                    if not self.workflow.deny():
                        return self._finish(State.ABSTAIN, "Five human denials reached; no changes applied.")
                    continue
                self._move(State.AUTHORIZED_WRITE)
                token = self.gate.approve(self.store, selected, expected_calendar=calendar, expected_policy=policy)
                self._event("write_requested", proposal=proposal_json(selected))
                self._event("tool_call", tool="apply_change", arguments={"proposal": proposal_json(selected)})
                started = perf_counter()
                try:
                    updated = apply_change(self.store, selected, token, self.gate)
                except ToolError as exc:
                    self._event("tool_error", tool="apply_change", error=exc.to_dict(),
                                elapsed_ms=round((perf_counter() - started) * 1000, 2))
                    raise
                self.committed = True  # Set immediately: never hide a successful commit if logging then fails.
                self._event("tool_result", tool="apply_change", result={"calendar_fingerprint": _snapshot_digest(updated)},
                            elapsed_ms=round((perf_counter() - started) * 1000, 2))
                self._event("write_committed", calendar_fingerprint=_snapshot_digest(updated), copy_path=self.store.copy_path)
                return self._finish(State.DONE, "Booked the new meeting and committed the approved calendar copy.")
            self._move(State.SELECT_CANDIDATE)
            return self._finish(State.ABSTAIN, "All permitted candidates were exhausted; no changes applied.")
        except (KeyboardInterrupt, EOFError):
            if self.workflow.state == State.HUMAN_APPROVAL:
                return self._finish(State.ABSTAIN, "Approval cancelled; no changes applied.")
            return self._finish(State.ERROR, "Run interrupted.", "interrupted")
        except ToolError as exc:
            return self._finish(State.ERROR, str(exc), exc.code)
        except OSError:
            # Logging can fail before OR after the atomic calendar commit.
            # Report that distinction and never silently retry a write.
            message = "Calendar copy was committed, but audit output failed." if self.committed else "File/log operation failed; no calendar change applied."
            if self.workflow.state not in (State.DONE, State.ERROR):
                self.workflow.move(State.ERROR)
            return RunResult("ERROR", message, self.committed, self.log.run_id, str(self.log.path),
                             str(self.log.summary_path), tuple(self.workflow.path), {}, error_code="audit_or_file_failed")

    def _display(self, proposal, calendar, policy) -> None:
        def label(slot):
            a, b = slot.start.astimezone(policy.tz), slot.end.astimezone(policy.tz)
            return f"{a:%Y-%m-%d %H:%M} to {b:%H:%M %Z}"
        self.observer("\nPROPOSAL (not yet applied)")
        self.observer(f"  ADD  {proposal.request.title!r}: {label(proposal.placement)}")
        if proposal.relocation is not None:
            move = proposal.relocation
            event = next(e for e in calendar.events if e.id == move.event_id)
            self.observer(f"  MOVE {event.title!r} [{event.priority.value}, movable={event.movable}]")
            self.observer(f"       {label(event.slot)} -> {label(move.target)}")
