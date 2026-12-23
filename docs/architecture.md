# Architecture Review: Calendar Rescheduling Agent

CSE 410/510 · Fall 2026 · Midterm architecture review

The system schedules a new meeting and may relocate at most one eligible existing event using synthetic local JSON data. Python tools calculate and validate feasibility; the LLM interprets requests and ranks/selects permitted candidates; the FSM controls transitions and budgets. Every write requires explicit human approval of the complete proposal and targets a calendar copy.

Revision scope: the deterministic tools, policy, filesystem boundary, JSON adapters, CLI, FSM/controller, gateway adapter, and controller-owned audit logs are implemented. The one-input relocation flow is covered by unit tests with test-only model doubles and mocked HTTP responses. The runnable agent always calls BullsAI. Real gateway access must be verified with the user's own key. Attendee-specific availability, notices, learned preferences, and versioned working-copy backups are deferred. Confidence-based automatic approval has been abandoned.

---

## 1. System overview and components

```mermaid
flowchart LR
  U[User request] --> C[CLI and bounded controller]
  C <--> G[BullsAI: parse and rank]
  C --> R[list_events / find_free_slots]
  C --> V[check_constraints / find_relocation_slots]
  D[(Calendar and policy)] --> R
  D --> V
  C --> H[Human reviews exact preview]
  H -->|Approval| W[apply_change]
  D --> W
  W --> M[(Working calendar)]
  M --> D
  C --> L[(JSONL trace and summary)]
```

The CLI collects input and the controller chooses each step. BullsAI returns
structured data. The read tools use calendar and policy snapshots to find
and validate candidates. Only the operator can approve the complete preview.
The write tool revalidates and atomically replaces the working copy, which
the next run reads. The controller records what happened in the run trace.

| Name | What it does, in one sentence | What it reads | What it writes |
|---|---|---|---|
| CLI entry (`run_agent.py`) | Accepts a request and displays the complete proposal for explicit approval. | User request and approval | Controller state |
| FSM/controller (`agent/workflow.py`, `agent/core.py`) | Enforces the revised transition table and finite budgets. | Request, tool results, candidate plan, approval outcome | Run state; JSONL trace and summary |
| LLM gateway adapter (`agent/llm.py`) | Interprets requests and ranks/selects feasible options. | Quoted request/event data, permitted candidates | No calendar writes |
| `agent/tools.py` | Implements the five deterministic tools and immutable scheduling models. | Calendar snapshots, proposals, trusted policy | Calendar working copy only through `apply_change` |
| `agent/policy.py` | Validates hard scheduling rules and search configuration. | `data/policy.json` | Nothing |
| `agent/guardrails.py` | Resolves data paths and enforces containment in the configured data root. | Trusted root and relative file names | Nothing |
| `agent/audit.py` | Writes timestamped controller-owned traces and final summaries. | Validated observations and decisions | `runs/<run_id>.jsonl` and summary JSON |
| `agent/errors.py` | Supplies stable error codes for controller routing. | Validation/operation failures | Nothing |
| `agent/tool_api.py` | Validates JSON arguments and serializes results; restricts write dispatch. | JSON arguments and configured store | Writes only through the trusted write adapter |
| Source calendar | Holds synthetic events and their independent scheduling attributes. | n/a | Never modified by the tools |
| Working calendar copy | Holds approved additions and optional relocations. | n/a | Atomic replacement by `apply_change` |

## 2. Environment

**Data sources the agent can access**

| Name | Format | How it is accessed |
|---|---|---|
| `data/calendar.json` | JSON array of synthetic events | Read-only starting calendar |
| `data/calendar_working.json` | JSON array of synthetic events | Active calendar once created; atomically replaced after approval |
| `data/policy.json` | Trusted JSON configuration | Read by adapters, approval gate, and final-write validation |

Events include `id`, `title`, offset-aware `start`/`end`, `priority`, `movable`, `time_flexible`, and optional `alternative_windows`. The policy defines a local timezone, recurring same-day working hours and weekdays, explicit protected intervals, and bounded-search limits. Original events remain busy even if outside current working hours; every new or relocated slot must satisfy current policy.

Attendee-specific files and outbox files are deferred. Controller-owned logs and final summaries are stored under `runs/`, separately from the tools' data-directory boundary. Pending-proposal persistence remains deferred.

**Data sources the agent cannot access**

| Name                                                                                                 | Why                                                                                                                        |
|------------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------|
| Real calendars, any account linked to a calendar (ie, Apple, Google, Outlook); our calendar is fake. | Out of scope: the project runs on synthetic data so that no real person is affected by a mistake |                          |
| Any file outside `data/` (source code, `.env`, home directory) | Tool paths are resolved with `Path.resolve` and rejected unless inside the configured data root. Controller-owned logs are a separate facility. |
| The open internet | The tools have no network operations. Only the controller's model adapter uses the LLM gateway. |

**External services**

| Service                                                               | Limit                                                                                                  | Authentication |
|-----------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------|---|
| University LLM gateway (`https://gateway.bullsai.buffalo.edu/v1`, default `openai/gpt-oss-120b`) | Per-key rate and quota set by the course gateway (open risk: exact numbers not confirmed by the team). | Bearer API key in the `GATEWAY_API_KEY` environment variable; never written to files or logs |

## 3. Tool inventory

| Tool | Input | Output | Error cases | Risk | Gate or hard limit |
|---|---|---|---|---|---|
| `list_events` | `CalendarSnapshot`, `TimeWindow`, policy | Intersecting events | bad range or unavailable data at load | read | Configured maximum range |
| `find_free_slots` | snapshot, duration, window, policy | Chronological slots | invalid duration/range, exhausted search budget | read | Configured grid, output cap, work cap |
| `check_constraints` | snapshot, complete proposal, policy | valid flag, violations, conflicts | malformed input at model/JSON validation | read | Full-window, policy, duration, overlap and relocation checks |
| `find_relocation_slots` | snapshot, proposal without a move, occupant id, policy | Feasible alternative slots | unknown event, invalid horizon, exhausted search budget | read | Movable occupant, explicit alternatives, at most one relocation |
| `apply_change` | store, proposal, exact approval token, trusted gate | Updated calendar snapshot/copy | missing/stale approval, invalid final schedule, locked/failed write | write | One-use approval, calendar and policy revalidation, atomic copy replacement |

Public names are retained from the current design, including `apply_change` from the original proposal. The older `apply_reschedule`, `get_availability`, and `send_notice` interfaces are not active tools.

`priority` is HIGH or LOW; `movable` and `time_flexible` are separate booleans. Existing HIGH events may be relocated when movable and within explicit authorized alternatives. A fixed incoming request must retain its preferred start. Relocations preserve duration and never cascade into a second move. All intervals are start-inclusive/end-exclusive, and all supplied timestamps need an explicit offset.

The policy file uses fixed EST (UTC−05:00 year-round), weekdays 09:00–17:00, no protected blocks, a 31-day search range, 5–480-minute duration, 5 returned candidates, a 15-minute search grid, and 10,000 slot checks. The source has six events. The saved calendar uses EST and internal comparisons use UTC. Empty results describe the configured grid; search exhaustion returns `search_budget_exhausted`.

Typed functions accept a `SchedulingPolicy`; trusted callers must pass the store's loaded policy. JSON adapters always load it. `call_tool` allowlists four read tools; `apply_change_json` is a separate trusted adapter for the FSM's authorized-write state. There is no model-accessible approval-issuance tool. Results use `{ok, data}` or `{ok: false, error: {code, message}}`; infeasible but well-formed constraint checks return `ok: true` with `valid: false`.

File names are relative to a configured `data/` root. Paths are resolved before containment checks; escapes, source/copy aliases and attempts to overwrite policy are rejected. Approval binds the proposal, store identity, full calendar fingerprint and validated policy. Successful commits consume the token. Writes are never automatically retried; the adjacent lock coordinates cooperating local writers.

## 4. Transition table

See the [current workflow diagram](workflow.md). The workflow is implemented in `agent/core.py` and `agent/workflow.py`. Terminal outcomes are `DONE`, `ABSTAIN`, `PARSE_FAILED`, `DETAILS_INCOMPLETE`, `MINIMUM`, and `ERROR`.

| From state | Event / guard | To state | Budget where relevant |
|---|---|---|---|
| IDLE | Request received | PARSE | n/a |
| PARSE | Parsing output available | VALIDATE_REQUEST | n/a |
| VALIDATE_REQUEST | Invalid output, retry remains | PARSE | 2 retries, then PARSE_FAILED |
| VALIDATE_REQUEST | Required details missing | DETAILS_INCOMPLETE | No invented fields |
| VALIDATE_REQUEST | Unsupported operation | MINIMUM | Read-only refusal |
| VALIDATE_REQUEST | Complete valid request | LOAD_CALENDAR | n/a |
| LOAD_CALENDAR | Calendar and policy loaded | GENERATE_CANDIDATES | Invalid data goes to ERROR |
| GENERATE_CANDIDATES | Deterministic options available for LLM ranking | VALIDATE_PLAN | Finite candidate set |
| GENERATE_CANDIDATES | No free or eligible relocation options | ABSTAIN | Empty free slots alone do not skip relocation |
| VALIDATE_PLAN | Permitted, unique, bounded candidate plan | SELECT_CANDIDATE | Invalid plan goes to ERROR |
| SELECT_CANDIDATE | Untried option and attempt budget remain | CHECK_CONSTRAINTS | Finite attempt budget |
| SELECT_CANDIDATE | No options or attempt budget exhausted | ABSTAIN | n/a |
| CHECK_CONSTRAINTS | Valid free placement | PARTIAL | Preview only |
| CHECK_CONSTRAINTS | Conflict with one eligible occupant | EVALUATE_MOVE | n/a |
| CHECK_CONSTRAINTS | Protected conflict or invalid placement | SELECT_CANDIDATE | Consume attempt / advance candidate |
| EVALUATE_MOVE | Valid complete relocation proposal | PARTIAL | At most one moved event |
| PARTIAL | Validated preview needs a decision | HUMAN_APPROVAL | No write authority |
| EVALUATE_MOVE | No feasible alternative | SELECT_CANDIDATE | Consume attempt / advance candidate |
| HUMAN_APPROVAL | Exact proposal explicitly approved | AUTHORIZED_WRITE | Always gated |
| HUMAN_APPROVAL | Denied and denial budget remains | SELECT_CANDIDATE | Fifth denial goes to ABSTAIN |
| HUMAN_APPROVAL | Cancelled / no response | ABSTAIN | CLI deadline: 10 minutes |
| AUTHORIZED_WRITE | Exact token, current calendar/policy, successful atomic write | DONE | No automatic write retry |
| AUTHORIZED_WRITE | Stale/invalid approval, constraint failure, write failure | ERROR | No implicit replan or authorization bypass |
| Any tool/LLM operation | Operational failure | ERROR | No silent continuation |

The confirmed candidate-attempt ceiling is 8. The controller generates at most 8 unique feasible proposals and validates a model-ranked permutation of their ids. Each selected candidate consumes an attempt. The tool output cap of 5 is a separate limit. The older 6-call GATHER loop, 20-call LLM ceiling, automatic stale replan, and NOTIFY branch are not the current FSM. Every backward edge must advance a candidate or consume a finite budget.

Model scope is limited to parsing and ranking. When only one feasible candidate exists, code selects it directly and records `ranking_not_needed`; the LLM ranks only when there are multiple options. At most three parse calls (initial plus two retries) and one ranking call occur. HTTP requests have a 30-second socket timeout, 2,048-token output cap and response-size bound. Low reasoning effort is the live default for the selected model. There are no automatic network retries or model replanning. There is no scripted fallback mode. The project root `.env` loads automatically; `demo/run_demo.py` calls the same live agent.

## 5. Memory table

| Type | Contents | Store | Lifespan | Deletion key |
|---|---|---|---|---|
| Working memory | Request, parsed intent, tool results, current proposal, retry counters | In-process controller and typed models | One run | `run_id` |
| Pending proposal | Proposal shown at the gate and one-use approval after yes | Process memory | Current review/run, subject to approval timeout | `run_id` |
| Audit log | States, tools, validations, gate decisions and timings | `runs/<run_id>.jsonl` | Until operator deletion | `run_id` |
| Calendar working copy | Approved add plus optional relocation; original source preserved | `data/calendar_working.json` | Across local runs | Configured file path |
| Learned user preferences | No learned preferences are stored | n/a | n/a | n/a |

## 6. Failure analysis

| Failure | Kind | Handling | What the user sees |
|---|---|---|---|
| Missing/malformed calendar or policy | Tool error | Coded failure; controller ERROR | No changes applied; diagnostic |
| Missing request details | Incomplete input | DETAILS_INCOMPLETE | Request for the missing details |
| Invalid parse after 2 retries | Schema failure | PARSE_FAILED | Parsing could not be completed |
| No free slot | Feasibility observation | Consider eligible single-event relocation, then ABSTAIN if exhausted | No fabricated availability |
| Hard policy or overlap violation | Candidate rejection | Try a new candidate within budget | Violated rule codes |
| Search computation budget exhausted | Tool error | `search_budget_exhausted`; controller ERROR | Feasibility remains unknown |
| Candidate budget or 5 denials exhausted | Normal bounded termination | ABSTAIN | No approved solution within budget |
| Approval stale after calendar/policy edit | Authorization failure | ERROR; fresh proposal/approval needed | Nothing written |
| Calendar copy write fails | Operational failure | ERROR; no automatic retry | Source and prior copy preserved for ordinary pre-commit failures |
| Model service failure | Operational failure | ERROR | No unvalidated continuation |

## 7. Human-oversight plan

**Gated actions and rules**

| Action | Rule |
|---|---|
| `apply_change` | Always requires explicit human approval of the complete add-and-optional-move proposal. No confidence threshold permits automatic writes. |
| Any reviewer edit | Revalidate the edited proposal and obtain fresh exact approval before writing. |
| Approval issuance | Trusted human-facing code only; never an LLM-callable tool. |

The earlier confidence-based auto-approval decision is abandoned. Approval is mandatory regardless of measured model accuracy.

**No-response deadline and fallback**

The deadline is 10 minutes after the gate is shown. After that no response counts. The fallback is `ABSTAIN`: nothing is applied and the user is told. Pending-proposal persistence remains deferred.

**What is logged for every decision**

Each run records `run_id`, timestamps, request, complete proposal, validator results, gate outcome, tool calls/results, model name, counters, and calendar/policy fingerprints. The controller owns the audit trail; tools cannot rewrite it. Approval tokens and model chain-of-thought are not logged. The CLI supports yes/no/cancel; an in-place proposal-edit UI and pending-proposal persistence remain deferred.

## 8. Threat table

| Asset | Adversary | Way in | Control, and its kind |
|---|---|---|---|
| Calendar integrity (`calendar_working.json`) | Author of a malicious event title | Event text returned by tools and included in model candidate data | Model prompts quote event text as data. Deterministic validation and exact approval bind the complete add-and-optional-relocation proposal before an atomic copy write. |
| Host files and secrets (`.env`, source, API key) | User or injected text asking for files outside `data/` | Tool arguments (paths, ids) chosen by the LLM | Paths resolved with `realpath` and rejected outside `data/` (scope). Tools run without shell or `eval`. |
| Attendee schedule privacy | A requester who asks for another person's details | The user request and `attendees.json` notes | Attendee-specific availability and privacy filtering are deferred; the current tool scope is one synthetic calendar. |
| API key | Anyone reading logs or repository | Run logs, committed files | Key read only from an environment variable. Known key values and sensitive token/authorization fields are redacted; raw HTTP error bodies and model reasoning are not logged. |
| Audit trail | Model or injected text that tries to hide an action | Tool calls | The controller owns the trace separately from callable tools. Log failures stop before a write when possible; failures after a committed write explicitly report that the calendar changed. Retrieval-alert detection is not implemented. |

**Every place untrusted text enters the system**

1. The user's typed request (CLI).
2. Event titles and scheduling fields in `calendar.json`, returned through `list_events`. Unsupported fields are rejected at JSON loading.
3. Attendee-specific data is deferred; no `get_availability` tool is currently exposed.
4. The reviewer's edits to the complete proposal at the gate.
5. LLM output (intent, tool arguments, candidate plan), treated as untrusted until schema and deterministic validation pass.
6. Gateway responses, including error messages.

`policy.json` is written by the team and is trusted.

## 9. Design defense

**Decision 1: A workflow graph with LLM calls inside nodes, not one free-running ReAct agent.**
Alternative considered: a single ReAct loop that interleaves reasoning and tool calls until it decides to stop (Yao et al., "ReAct: Synergizing Reasoning and Acting in Language Models," ICLR 2023). Rejected because the gate, the retry limits, and the terminal states are explicit edges in a graph, so they are easy to test and cannot be skipped by the model. In a free-running loop the stopping point and the order of write tools are decided by the model. The revised design uses a finite candidate plan with bounded ReAct-style observation and selection. The FSM owns all transitions and exhaustion exits; tools determine feasibility and the LLM ranks/selects options.

**Decision 2: Mandatory exact approval before one atomic calendar-copy write.**
Alternatives considered: a gate before every read, or auto-apply based on confidence. Read-only tools do not require approval, while every write does. A proposal contains the new event and at most one existing-event relocation; both are shown and approved together. The original calendar remains read-only. Notifications and versioned working-copy backups are deferred. Calendar or policy edits invalidate approval.

**Decision 3: Persist approved calendar state and run traces.**
Alternative considered: a persistent store of learned preferences ("this user likes mornings"). Rejected for this version because a poisoned entry (from injected event text) would persist and affect later runs, and the project's scope is a single bounded task. Standing preferences come from team-controlled `policy.json`. Attendee-specific configuration is deferred.

## 10. AI Use Statement

Claude assisted with the original architecture structure and tables. Codex assisted with the implementation and submission revisions to the workflow, evaluation and architecture documentation. See the final report for details.
