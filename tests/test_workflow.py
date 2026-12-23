"""State transitions and budget enforcement independently of the model."""

import pytest
from agent.errors import ToolError
from agent.workflow import Budgets, EDGES, State, TERMINALS, Workflow


def test_defaults_match_agreed_budgets():
    assert Budgets() == Budgets(parse_retries=2, candidate_attempts=8, human_denials=5)


def test_approval_cannot_be_skipped():
    flow = Workflow()
    with pytest.raises(ToolError):
        flow.move(State.AUTHORIZED_WRITE)
    assert all(State.AUTHORIZED_WRITE not in targets for source, targets in EDGES.items() if source != State.HUMAN_APPROVAL)
    pending, visited = [State.IDLE], {State.HUMAN_APPROVAL}
    while pending:
        state = pending.pop()
        if state in visited:
            continue
        visited.add(state)
        pending.extend(EDGES.get(state, ()))
    assert State.AUTHORIZED_WRITE not in visited


def test_eight_attempts_are_a_hard_ceiling():
    flow = Workflow(state=State.SELECT_CANDIDATE)
    assert all(flow.next_candidate() for _ in range(8))
    assert flow.next_candidate() is False and flow.candidate_attempts == 8


def test_parse_retry_and_denial_ceiling():
    flow = Workflow(state=State.VALIDATE_REQUEST)
    assert flow.retry_parse() and flow.retry_parse() and not flow.retry_parse()
    flow.state = State.HUMAN_APPROVAL
    assert [flow.deny() for _ in range(5)] == [True, True, True, True, False]


@pytest.mark.parametrize("terminal", TERMINALS)
def test_terminal_states_cannot_resume(terminal):
    with pytest.raises(ToolError):
        Workflow(state=terminal).move(State.PARSE)


def test_llm_calls_are_bounded_without_replanning():
    flow = Workflow()
    for _ in range(4):
        flow.model_call()
    with pytest.raises(ToolError):
        flow.model_call()
