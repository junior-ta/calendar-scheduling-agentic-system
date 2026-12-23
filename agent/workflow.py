"""Code-owned transitions and finite budgets. The LLM cannot choose a state."""

from dataclasses import dataclass, field
from enum import Enum

from agent.errors import ToolError


class State(str, Enum):
    IDLE = "IDLE"
    PARSE = "PARSE"
    VALIDATE_REQUEST = "VALIDATE_REQUEST"
    LOAD_CALENDAR = "LOAD_CALENDAR"
    GENERATE_CANDIDATES = "GENERATE_CANDIDATES"
    VALIDATE_PLAN = "VALIDATE_PLAN"
    SELECT_CANDIDATE = "SELECT_CANDIDATE"
    CHECK_CONSTRAINTS = "CHECK_CONSTRAINTS"
    EVALUATE_MOVE = "EVALUATE_MOVE"
    PARTIAL = "PARTIAL"
    HUMAN_APPROVAL = "HUMAN_APPROVAL"
    AUTHORIZED_WRITE = "AUTHORIZED_WRITE"
    DONE = "DONE"
    ABSTAIN = "ABSTAIN"
    PARSE_FAILED = "PARSE_FAILED"
    DETAILS_INCOMPLETE = "DETAILS_INCOMPLETE"
    MINIMUM = "MINIMUM"
    ERROR = "ERROR"


TERMINALS = {State.DONE, State.ABSTAIN, State.PARSE_FAILED, State.DETAILS_INCOMPLETE, State.MINIMUM, State.ERROR}
EDGES = {
    State.IDLE: {State.PARSE},
    State.PARSE: {State.VALIDATE_REQUEST},
    State.VALIDATE_REQUEST: {State.PARSE, State.LOAD_CALENDAR, State.PARSE_FAILED, State.DETAILS_INCOMPLETE, State.MINIMUM},
    State.LOAD_CALENDAR: {State.GENERATE_CANDIDATES},
    State.GENERATE_CANDIDATES: {State.VALIDATE_PLAN, State.ABSTAIN},
    State.VALIDATE_PLAN: {State.SELECT_CANDIDATE},
    State.SELECT_CANDIDATE: {State.CHECK_CONSTRAINTS, State.ABSTAIN},
    State.CHECK_CONSTRAINTS: {State.EVALUATE_MOVE, State.PARTIAL, State.SELECT_CANDIDATE},
    State.EVALUATE_MOVE: {State.PARTIAL, State.SELECT_CANDIDATE},
    State.PARTIAL: {State.HUMAN_APPROVAL},
    State.HUMAN_APPROVAL: {State.AUTHORIZED_WRITE, State.SELECT_CANDIDATE, State.ABSTAIN},
    State.AUTHORIZED_WRITE: {State.DONE},
}


@dataclass(frozen=True)
class Budgets:
    parse_retries: int = 2  # Two retries means at most three parsing calls.
    candidate_attempts: int = 8
    human_denials: int = 5

    def __post_init__(self) -> None:
        for name, minimum in (("parse_retries", 0), ("candidate_attempts", 1), ("human_denials", 1)):
            value = getattr(self, name)
            if type(value) is not int or value < minimum:
                raise ValueError(f"Invalid budget: {name}")


@dataclass
class Workflow:
    budgets: Budgets = field(default_factory=Budgets)
    state: State = State.IDLE
    path: list[str] = field(default_factory=lambda: [State.IDLE.value])
    parse_retries: int = 0
    candidate_attempts: int = 0
    human_denials: int = 0
    llm_calls: int = 0

    def move(self, target: State) -> None:
        if self.state in TERMINALS or (target != State.ERROR and target not in EDGES.get(self.state, set())):
            raise ToolError(f"Forbidden transition: {self.state.value} -> {target.value}", code="invalid_transition")
        self.state = target
        self.path.append(target.value)

    def retry_parse(self) -> bool:
        if self.state != State.VALIDATE_REQUEST:
            raise ToolError("Parse retry requested in wrong state", code="invalid_transition")
        if self.parse_retries >= self.budgets.parse_retries:
            return False
        self.parse_retries += 1
        return True

    def next_candidate(self) -> bool:
        if self.state != State.SELECT_CANDIDATE:
            raise ToolError("Candidate selected in wrong state", code="invalid_transition")
        if self.candidate_attempts >= self.budgets.candidate_attempts:
            return False
        self.candidate_attempts += 1
        return True

    def deny(self) -> bool:
        if self.state != State.HUMAN_APPROVAL:
            raise ToolError("Denial outside approval state", code="invalid_transition")
        self.human_denials += 1
        return self.human_denials < self.budgets.human_denials

    def model_call(self) -> None:
        # Parsing (initial + retries) and ONE ranking call; no replanning loop.
        if self.llm_calls >= self.budgets.parse_retries + 2:
            raise ToolError("Model call budget exhausted", code="llm_budget_exhausted")
        self.llm_calls += 1
