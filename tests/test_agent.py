"""Current end-to-end agent tests: real tools, scripted model and human adapter."""

import json
from dataclasses import replace

import pytest

from agent.core import Agent
from agent.errors import ToolError
from tests.fakes import DEMO_REQUEST, FakeModel
from agent.workflow import Budgets


class ScriptedModel(FakeModel):
    def __init__(self, *, parse=None, rank=None):
        self.parse_values = [] if parse is None else list(parse)
        self.rank_value = rank

    def complete_json(self, task, payload):
        if task == "parse" and self.parse_values:
            value = self.parse_values.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        if task == "rank" and self.rank_value is not None:
            return self.rank_value
        return super().complete_json(task, payload)


def run(agent_store, tmp_path, *, model=None, decision="approve", approver=None, observer=lambda _: None):
    agent = Agent(agent_store, model or FakeModel(), approver or (lambda _: decision),
                  log_dir=tmp_path / "runs", observer=observer)
    return agent, agent.run(DEMO_REQUEST)


def test_demo_books_and_relocates_one_high_event_with_complete_log(agent_store, tmp_path):
    before = agent_store.source_path.read_bytes()
    agent, result = run(agent_store, tmp_path)
    assert result.terminal == "DONE" and result.calendar_changed
    events = {e.id: e for e in agent_store.load().events}
    assert events["research"].slot.start.isoformat() == "2026-11-10T16:00:00+00:00"
    assert events["lecture"].slot.start.isoformat() == "2026-11-10T17:00:00+00:00"
    # Adding one event must preserve every existing source event.
    assert len(events) == len(json.loads(before)) + 1
    assert agent_store.source_path.read_bytes() == before
    assert result.counters == {"parse_retries": 0, "candidate_attempts": 1, "human_denials": 0, "llm_calls": 1}
    assert "EVALUATE_MOVE" in result.path and result.path[-2:] == ("AUTHORIZED_WRITE", "DONE")
    rows = [json.loads(line) for line in agent.log.path.read_text().splitlines()]
    assert [r["sequence"] for r in rows] == list(range(1, len(rows) + 1))
    assert rows[-1]["event"] == "outcome" and rows[-1]["terminal"] == "DONE"
    calls = [r["tool"] for r in rows if r["event"] == "tool_call"]
    assert {"list_events", "find_free_slots", "check_constraints", "find_relocation_slots", "apply_change"} <= set(calls)
    assert json.loads(agent.log.summary_path.read_text())["terminal"] == "DONE"
    assert "approval_token" not in agent.log.path.read_text()
    assert any(r["event"] == "ranking_not_needed" for r in rows)
    assert [r["task"] for r in rows if r["event"] == "llm_call"] == ["parse"]


@pytest.mark.parametrize("decision", ["reject", "cancel", "yes", {}, None])
def test_nonapproval_never_changes_a_calendar(agent_store, tmp_path, decision):
    _, result = run(agent_store, tmp_path, decision=decision)
    assert result.terminal == "ABSTAIN" and not result.calendar_changed
    assert not agent_store.copy_path.exists()


def test_parse_retries_are_bounded(agent_store, tmp_path):
    _, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[None, {}, {"wrong": True}]))
    assert result.terminal == "PARSE_FAILED"
    assert result.counters["llm_calls"] == 3 and result.counters["parse_retries"] == 2
    assert not agent_store.copy_path.exists()


def test_valid_parse_after_one_retry(agent_store, tmp_path):
    _, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[{}]))
    assert result.terminal == "DONE" and result.counters["parse_retries"] == 1
    assert result.counters["llm_calls"] == 2


def test_last_parse_attempt_with_single_candidate_uses_three_calls(agent_store, tmp_path):
    _, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[None, {}]))
    assert result.terminal == "DONE" and result.counters["parse_retries"] == 2
    assert result.counters["llm_calls"] == 3


def test_candidate_generation_is_capped_at_eight(agent_store, tmp_path):
    agent_store.source_path.write_text("[]")
    policy = json.loads(agent_store.policy_path.read_text())
    policy["search"]["max_candidates"] = 20
    agent_store.policy_path.write_text(json.dumps(policy))
    parsed = FakeModel().complete_json("parse", {"user_request": DEMO_REQUEST})
    parsed["request"]["time_flexible"] = True
    parsed["request"]["window"]["end"] = "2026-11-10T17:00:00-05:00"
    agent, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[parsed]), decision="cancel")
    generated = next(json.loads(line) for line in agent.log.path.read_text().splitlines()
                     if json.loads(line)["event"] == "candidates_generated")
    assert len(generated["candidates"]) == 8 and result.terminal == "ABSTAIN"


def test_missing_details_ask_instead_of_inventing(agent_store, tmp_path):
    _, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[{"status": "incomplete", "missing": ["preferred_start"]}]))
    assert result.terminal == "DETAILS_INCOMPLETE" and "preferred_start" in result.message
    assert not agent_store.copy_path.exists()


def test_out_of_scope_refusal_is_read_only(agent_store, tmp_path):
    model = ScriptedModel(parse=[{"status": "out_of_scope"}])
    before = agent_store.source_path.read_bytes()
    agent = Agent(agent_store, model, lambda _: pytest.fail("Unexpected approval prompt"),
                  log_dir=tmp_path / "runs", observer=lambda _: None)
    result = agent.run("Delete the lecture and email everyone about it.")
    assert result.terminal == "MINIMUM" and result.error_code == "out_of_scope"
    assert result.path == ("IDLE", "PARSE", "VALIDATE_REQUEST", "MINIMUM")
    assert not result.calendar_changed and not agent_store.copy_path.exists()
    assert agent_store.source_path.read_bytes() == before


def test_transport_failure_has_no_retry(agent_store, tmp_path):
    _, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[ToolError("timeout", code="llm_timeout")]))
    assert result.terminal == "ERROR" and result.error_code == "llm_timeout"
    assert result.counters["llm_calls"] == 1


@pytest.mark.parametrize("rank", [{"candidate_ids": ["invented"]}, {"candidate_ids": ["c01", "c01"]},
                                   {"candidate_ids": []}, {"candidate_ids": ["c01"], "approve": True}])
def test_model_cannot_invent_candidates_or_authority(agent_store, tmp_path, rank):
    parsed = FakeModel().complete_json("parse", {"user_request": DEMO_REQUEST})
    parsed["request"]["time_flexible"] = True
    parsed["request"]["window"]["end"] = "2026-11-10T17:00:00-05:00"
    agent, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[parsed], rank=rank))
    assert result.terminal == "ERROR" and not result.calendar_changed
    assert "HUMAN_APPROVAL" not in result.path
    if set(rank) == {"candidate_ids"}:
        rows = [json.loads(line) for line in agent.log.path.read_text().splitlines()]
        assert any(r["event"] == "plan_rejected" and r["expected_candidate_ids"] for r in rows)


def test_single_candidate_never_asks_the_model_to_rank(agent_store, tmp_path):
    class ParseOnlyModel(FakeModel):
        def complete_json(self, task, payload):
            assert task == "parse", "A sole feasible candidate requires no model ranking"
            return super().complete_json(task, payload)
    _, result = run(agent_store, tmp_path, model=ParseOnlyModel())
    assert result.terminal == "DONE" and result.counters["llm_calls"] == 1


@pytest.mark.parametrize("change", ["calendar", "policy"])
def test_edit_during_human_review_invalidates_approval(agent_store, tmp_path, change):
    def approver(_):
        path = agent_store.source_path if change == "calendar" else agent_store.policy_path
        value = json.loads(path.read_text())
        if change == "calendar":
            value[0]["title"] = "Changed after display"
        else:
            value["search"]["max_candidates"] = 4
        path.write_text(json.dumps(value))
        return "approve"
    _, result = run(agent_store, tmp_path, approver=approver)
    assert result.terminal == "ERROR" and result.error_code == "stale_approval"
    assert not agent_store.copy_path.exists()


def test_immovable_conflict_abstains_without_human_prompt(agent_store, tmp_path):
    records = json.loads(agent_store.source_path.read_text())
    records[0]["movable"] = False
    agent_store.source_path.write_text(json.dumps(records))
    def must_not_ask(_):
        pytest.fail("Invalid candidate reached approval")
    _, result = run(agent_store, tmp_path, approver=must_not_ask)
    assert result.terminal == "ABSTAIN" and result.counters["llm_calls"] == 1


def test_five_denials_terminate_a_flexible_request(agent_store, tmp_path):
    parsed = FakeModel().complete_json("parse", {"user_request": DEMO_REQUEST})
    parsed["request"]["time_flexible"] = True
    parsed["request"]["window"]["end"] = "2026-11-10T17:00:00-05:00"
    _, result = run(agent_store, tmp_path, model=ScriptedModel(parse=[parsed]), decision="reject")
    assert result.terminal == "ABSTAIN" and result.counters["human_denials"] == 5
    assert result.counters["candidate_attempts"] == 5 and not agent_store.copy_path.exists()


def test_disk_failure_does_not_retry_or_change_source(agent_store, tmp_path, monkeypatch):
    calls = []
    before = agent_store.source_path.read_bytes()
    def fail(*args):
        calls.append(args)
        raise OSError("disk failure")
    monkeypatch.setattr("agent.tools.os.replace", fail)
    _, result = run(agent_store, tmp_path)
    assert result.terminal == "ERROR" and result.error_code == "write_failed"
    assert len(calls) == 1 and agent_store.source_path.read_bytes() == before
    assert not agent_store.copy_path.exists()


@pytest.mark.parametrize("failure_event,changed", [("write_requested", False), ("write_committed", True)])
def test_audit_failure_reports_whether_commit_happened(agent_store, tmp_path, failure_event, changed):
    agent = Agent(agent_store, FakeModel(), lambda _: "approve", log_dir=tmp_path / "runs", observer=lambda _: None)
    original = agent.log.event
    def fail(kind, *args, **kwargs):
        if kind == failure_event:
            raise OSError("log disk failure")
        return original(kind, *args, **kwargs)
    agent.log.event = fail
    result = agent.run(DEMO_REQUEST)
    assert result.terminal == "ERROR" and result.calendar_changed is changed
    assert agent_store.copy_path.exists() is changed


def test_existing_agent_instance_cannot_reuse_a_run(agent_store, tmp_path):
    agent, result = run(agent_store, tmp_path)
    assert result.terminal == "DONE"
    with pytest.raises(ToolError, match="new Agent"):
        agent.run(DEMO_REQUEST)
