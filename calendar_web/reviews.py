"""Bridge one browser review at a time to the original Agent run."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Condition, Thread
from time import monotonic
from uuid import uuid4

from agent.core import Agent
from agent.errors import ToolError


def local_slot(slot, tz):
    return {"start": slot.start.astimezone(tz).isoformat(),
            "end": slot.end.astimezone(tz).isoformat()}


def display_event(event, tz):
    return {"id": event.id, "title": event.title, "movable": event.movable,
            **local_slot(event.slot, tz)}


def preview_for(proposal, calendar, policy):
    tz = policy.tz
    request = proposal.request
    added = display_event(request.as_event(proposal.placement), tz)
    before = [display_event(event, tz) for event in calendar.events]
    after = list(before)
    moved = None
    if proposal.relocation:
        move = proposal.relocation
        index, original = next((i, event) for i, event in enumerate(before) if event["id"] == move.event_id)
        after[index] = {**original, **local_slot(move.target, tz)}
        moved = {"from": original, "to": after[index]}
    return {"before": before, "after": [*after, added], "added": added, "moved": moved,
            "requested_start": request.preferred_start.astimezone(tz).isoformat(),
            "duration_minutes": int(request.duration.total_seconds() // 60),
            "priority": request.priority.value, "timezone": policy.timezone_name}


@dataclass
class ReviewRun:
    id: str
    provider: str
    phase: str = "working"
    preview: dict | None = None
    decision: str | None = None
    deadline: float = 0
    expires_at: str | None = None
    terminal: str | None = None
    message: str | None = None
    error_code: str | None = None
    calendar_changed: bool = False

    def status(self) -> dict:
        return {"id": self.id, "provider": self.provider, "phase": self.phase, "preview": self.preview,
                "expires_at": self.expires_at, "terminal": self.terminal,
                "message": self.message, "error_code": self.error_code,
                "calendar_changed": self.calendar_changed}


class Reviews:
    def __init__(self, store, log_dir: Path, review_seconds: float):
        self.store, self.log_dir = store, log_dir
        self.review_seconds = review_seconds
        self.condition = Condition()
        self.runs: dict[str, ReviewRun] = {}
        self.thread: Thread | None = None
        self.closed = False

    def start(self, text: str, provider: str, model_factory) -> dict:
        with self.condition:
            if self.closed or (self.thread and self.thread.is_alive()):
                raise ToolError("A scheduling request is already active.", code="busy")
            if len(self.runs) == 16:
                del self.runs[next(iter(self.runs))]
            run = ReviewRun(uuid4().hex, provider)
            self.runs[run.id] = run
            self.thread = Thread(target=self._work, args=(run, text, model_factory),
                                 name="calendar-agent", daemon=True)
            self.thread.start()
            return run.status()

    def _find(self, run_id: str) -> ReviewRun:
        run = self.runs.get(run_id)
        if run is None:
            raise ToolError("This review is no longer available. Submit a new request.", code="review_missing")
        return run

    def status(self, run_id: str) -> dict:
        with self.condition:
            return self._find(run_id).status()

    def decide(self, run_id: str, decision: str) -> dict:
        with self.condition:
            run = self._find(run_id)
            if self.closed or run.phase != "review" or run.decision or monotonic() >= run.deadline:
                raise ToolError("This review is closed or already decided.", code="review_closed")
            run.decision = decision
            run.phase = "finishing"
            self.condition.notify_all()
            return run.status()

    def _review(self, run, proposal, calendar, policy) -> str:
        preview = preview_for(proposal, calendar, policy)
        with self.condition:
            if self.closed:
                return "cancel"
            run.preview = preview
            run.deadline = monotonic() + self.review_seconds
            run.expires_at = (datetime.now(timezone.utc) + timedelta(seconds=self.review_seconds)).isoformat()
            run.phase = "review"
            if not self.condition.wait_for(lambda: run.decision is not None or self.closed,
                                           timeout=max(0, run.deadline - monotonic())):
                run.decision = "expired"
            run.phase = "finishing"
            return run.decision if run.decision in ("approve", "cancel") else "cancel"

    def _work(self, run, text, model_factory):
        agent = None
        try:
            agent = Agent(self.store, model_factory(), log_dir=self.log_dir,
                          observer=lambda _: None, review_with_snapshot=partial(self._review, run))
            result = agent.run(text)
            terminal, message, code = result.terminal, result.message, result.error_code
        except ToolError as exc:
            terminal, message, code = "ERROR", str(exc), exc.code
        except Exception:
            terminal, message, code = "ERROR", "Unexpected scheduling error.", "internal_error"
        with self.condition:
            run.calendar_changed = bool(agent and agent.committed)
            if run.decision == "expired":
                message, code = "Review expired. Submit the request again to get a fresh preview.", "review_expired"
            run.terminal, run.message, run.error_code = terminal, message, code
            run.phase = "complete"

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
