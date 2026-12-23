# Workflow and release modes

```mermaid
flowchart TD
  IDLE --> PARSE --> VALIDATE_REQUEST
  VALIDATE_REQUEST -->|invalid, retry available| PARSE
  VALIDATE_REQUEST -->|retry budget spent| PARSE_FAILED
  VALIDATE_REQUEST -->|missing fields| DETAILS_INCOMPLETE
  VALIDATE_REQUEST -->|unsupported request| MINIMUM
  VALIDATE_REQUEST -->|ready| LOAD_CALENDAR --> GENERATE_CANDIDATES
  GENERATE_CANDIDATES -->|none| ABSTAIN
  GENERATE_CANDIDATES -->|one selected or several ranked| VALIDATE_PLAN --> SELECT_CANDIDATE
  SELECT_CANDIDATE -->|none or budget spent| ABSTAIN
  SELECT_CANDIDATE -->|try next| CHECK_CONSTRAINTS
  CHECK_CONSTRAINTS -->|valid| PARTIAL
  CHECK_CONSTRAINTS -->|relocation| EVALUATE_MOVE
  CHECK_CONSTRAINTS -->|invalid| SELECT_CANDIDATE
  EVALUATE_MOVE -->|valid| PARTIAL
  EVALUATE_MOVE -->|invalid| SELECT_CANDIDATE
  PARTIAL -->|preview only| HUMAN_APPROVAL
  HUMAN_APPROVAL -->|approved| AUTHORIZED_WRITE -->|commit| DONE
  HUMAN_APPROVAL -->|denied with budget left| SELECT_CANDIDATE
  HUMAN_APPROVAL -->|cancel or denial limit| ABSTAIN
  AUTHORIZED_WRITE -->|stale or failed write| ERROR
  VALIDATE_PLAN -->|invalid ranking| ERROR
```

The graph shows the conditional transitions from `EDGES` in `agent/workflow.py`.
Operational exceptions can also reach `ERROR` from any nonterminal state. The
six terminals are `DONE`, `ABSTAIN`, `PARSE_FAILED`, `DETAILS_INCOMPLETE`,
`MINIMUM`, and `ERROR`. `DONE` is full service. `PARTIAL` is a validated preview
pending approval, with no calendar mutation. `MINIMUM` is a read-only refusal
that states the supported scope. A later interactive request starts at `IDLE`
with fresh budgets and sees any previously approved working-calendar state.
