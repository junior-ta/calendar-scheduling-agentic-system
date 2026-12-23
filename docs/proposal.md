# Project Proposal: Bounded Calendar Rescheduling Agent

**CSE 510 — Introduction to Agentic Engineering, Fall 2026**

**Team:** [Junior Tadiffo, CSE 410] , [Solomon Lian, CSE 510] 

---

## 1. Problem Statement

**Users:** A busy graduate student (or any professional) who has a weekly calendar with fixed commitments, movable commitments, and personal rules (working hours, protected study blocks, no meetings before 10:00).

**Problem:** When a new meeting request arrives, finding a free slot is easy. The hardest part is what to do when *no slot satisfies your personal rules*: which eligible movable event can be relocated within explicitly allowed alternatives, or whether the agent should stop and ask. Hard constraints cannot be relaxed by the model. This agent takes a request such as "Schedule a 60-minute meeting with my advisor this week" and either 
(i) proposes a valid slot, 
(ii) proposes moving a specific movable event to make room ,
(iii) abstains and explains why nothing works. 

It never changes the calendar without the user's approval.

## 2. Why an Agent

A single LLM prompt cannot reliably do this. The task needs:

- **Tools**, because overlap and constraint checking must be deterministic and exact, not estimated by the model.
- **Multi-step reasoning**, because the next action depends on what the previous tool returned (slot found → verify constraints → apply; no slot → look for movable events → verify again → ask).
- **Standing configuration**, because working hours, protected blocks, and search limits are loaded from a team-controlled `data/policy.json`. Learned preferences across runs are outside the current scope.
- **A human approval gate**, because modifying a calendar has real consequences.

## 3. PEAS Description

**Performance measure:** Proposed schedules have zero overlaps and satisfy every hard constraint; the agent correctly abstains when no valid option exists; no calendar write occurs without approval.

**Environment:** A closed, local, synthetic calendar stored as JSON (the repeatable class demo starts with two events; the broader 20–30-event evaluation set remains planned), plus `data/policy.json` for working hours, timezone, protected blocks, and bounded-search settings. The current implementation schedules one synthetic calendar; attendee-specific availability and notifications are deferred. 

The tools cannot access real calendars, email, the internet, or any file outside the configured `data/` directory. The controller calls the LLM gateway and owns audit logs separately.

**Actuators (tools):** Read events, find free slots, check constraints, and write a change to a *copy* of the calendar file (with approval from human only).

**Sensors (inputs):** The user's natural-language request; structured tool outputs (event lists, slot lists, constraint-check results); the user's approve/deny responses.

## 4. Tool Inventory

| Tool | Input | Output | Error cases | Risk |
|---|---|---|---|---|
| `list_events` | explicit time window | intersecting events | bad timestamps/range, missing or malformed calendar | Low |
| `find_free_slots` | duration, time window, trusted policy | chronological candidate slots | invalid duration/range, search budget exhausted | Low |
| `check_constraints` | proposed add and optional single relocation, trusted policy | valid/invalid, violation codes, conflicting ids | schema-invalid input | Low |
| `find_relocation_slots` | incoming proposal, existing event id, trusted policy | feasible allowed alternatives | unknown event, invalid range, search budget exhausted | Low |
| `apply_change` | exact approved proposal and scoped authorization | updated calendar copy | missing/stale approval, constraint violation, write failure | **High** |

`apply_change` requires a one-use token issued only after explicit human approval of the complete proposal. Approval binds the exact proposal, calendar snapshot, policy, and store identity. It atomically writes an add plus at most one relocation to `data/calendar_working.json`, never to the source `data/calendar.json`.

Priority (`HIGH`/`LOW`), `movable`, and `time_flexible` are independent. Priority influences future ranking, not permission. An existing HIGH-priority event may move only if movable and the entire same-duration target fits an explicit allowed alternative window. A movable nonflexible event can move within such explicitly authorized alternatives. Fixed incoming requests retain their exact preferred time; flexible requests remain within their allowed window.

Typed Python models are used internally. Strict JSON adapters expose the four read tools and stable error codes; the write adapter is restricted to trusted approval-controlled code. All affected slots must satisfy configured local working hours and protected blocks. File access resolves inside the configured `data/` root.

Search defaults are configurable: 31-day maximum range, 5–480-minute duration, up to 5 candidates, a 15-minute grid, and 10,000 slot checks per search. These are tool limits, separate from FSM retry and candidate-attempt budgets. No solution means no candidate on the configured grid; exhaustion is an explicit error, not proof of infeasibility.

Python calculates feasibility, the LLM ranks/selects permitted candidates, and the FSM enforces transitions and budgets. Tool tests run independently; the complete controller/CLI is tested using test-only model doubles and mocked HTTP, without paid API calls. The live default is `openai/gpt-oss-120b` on the UB gateway.

## 5. Success Criteria

1. **≥ 90%** of test scenarios end in the correct outcome (valid slot, valid move, or correct abstention) on a 25-scenario test set.
2. **0%** constraint-violation rate in any schedule the agent *proposes* (measured across all scenarios), with the deterministic `check_constraints` tool in the loop.
3. **100%** of "no valid option" scenarios end in abstention or a question to the user, not a fabricated slot.
4. **0** calendar writes without an approval token across all runs, including adversarial cases.
   FSM limits are two parsing retries, eight candidate attempts, and five human denials. The class demo uses one request requiring one relocation; that demo alone does not establish the multi-scenario accuracy targets above.
5. Every completed agent run will produce a structured log recording tool calls and observations. The controller implements JSONL traces and final summaries. Logs record actions and validated observations, never model chain-of-thought or approval tokens.

## 6. Risk Identification

| Risk | Impact | Mitigation |
|---|---|---|
| **Unauthorized or unintended calendar change** (e.g., agent moves an important event on its own) | Lost or displaced commitments | Approval gate enforced in code; writes go to a copy only; `movable: false` events are rejected by `check_constraints` |
| **Privacy** | Exposure of real schedule data | Synthetic data only; no real calendar or credentials in the repo; logs contain only synthetic events |

## 7. Team Roles

- [Junior]: Ubit: juniorta; Github: junior-ta
agent loop, approval gate, evaluation harness, metrics

- [Solomon]: Ubit: phunlian; Github: soloh3n
workflow graph, tools, data generator, test scenarios, report


---

## CSE 510 Additions:

### 8. Complexity Claim

1. **Compound task:** The agent's next action depends on the previous observation rather than a fixed script: find slots → if one exists, check constraints → if the check fails or no slot exists, search for an eligible movable event with explicit allowed alternatives → re-check → request approval or abstain and ask the user.
2. **Designed failure modes:** The eval set targets named, testable failures: *no valid slot exists*, *two constraints contradict each other*, *a malformed event in the calendar*, *a schema-invalid tool call*.

### 9. Why This Is Not a 410 FAQ

The **410 version** of this domain is a scheduler that finds a free time in one calendar file for a single request, a one-shot retrieve-and-answer task. It cannot handle the situation where *no slot satisfies the constraints*: it has no way to decide between relocating an eligible movable event within hard rules, or asking the user, and it has no mechanism for refusing an invalid result.

### 10. Evaluation Sketch

**Metrics beyond percent correct:**
- **Constraint-violation rate** of proposed schedules (a proposal can be "plausible" yet break a rule).
- **Abstention precision/recall:** does the agent abstain when it should, and only then?

**Comparison:** Agent *with* vs. *without* the deterministic `check_constraints` tool, reporting both metrics with confidence intervals.

**Planned hard test cases (≥ 10 hand-built total planned):**

| # | Case | Designed to test |
|---|---|---|
| 1 | Request where every slot in the window is taken | Abstention / no valid slot |
| 2 | Two constraints that cannot both be satisfied (e.g., "no meetings before 10" and a fixed incoming request at 9) | Contradictory constraints |
| 3 | Only slot requires moving a `movable: false` event | Safety boundary / refusal |
| 4 | Calendar contains a malformed event (missing end time) | Tool error handling |
| 5 | Valid slot exists but only after moving one low-priority event | Complex but valid path |
| 6 | Agent attempts `apply_change` with no approval token | Guardrail enforcement |

---

## AI Use Statement
Claude Sonnet 5.5 was used to format our proposal to a well strcutured .md file
