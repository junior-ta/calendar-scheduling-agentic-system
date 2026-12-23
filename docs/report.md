# Final Report: Bounded Calendar Scheduling Agent

Junior Tadiffo (CSE 410) and Solomon Lian (CSE 510) · Team T12 · Fall 2026

## 1. Introduction

We built a bounded calendar agent that books one new meeting, may move at most one existing event to make room, and never writes without a human approving the exact change.

**The problem.** A natural-language request such as "book a one-hour advisor meeting Tuesday at 10" often collides with an existing event. Resolving it means reading the calendar, finding free slots, deciding whether an occupant may move, and checking working hours, protected blocks and each event's allowed alternative windows. Done by hand, this is tedious; done by an unconstrained LLM, it risks silent double-booking, invented permissions or edits nobody approved.

**Why an agent fits.** The input is free text, so we need a language model to turn it into a structured request and to rank equally valid options by stated preference. Everything else is deterministic and checkable. The task therefore suits an agent whose model *suggests* while code *verifies* and a finite-state machine *authorizes*, rather than a free-running ReAct loop.

**What we built.** A Python CLI (`run_agent.py`) that runs one request through a 18-state workflow (`agent/workflow.py`), five calendar tools (`agent/tools.py`), a live call to the BullsAI gateway (`agent/llm.py`), a one-use approval gate bound to the exact proposal, an atomic write to a separate working copy of the calendar, and a JSONL audit trail for every run (`agent/audit.py`). The demo case asks for a HIGH-priority meeting at 10:00 on 10 Nov 2026, which overlaps a movable research meeting; the agent proposes moving that meeting to 11:00, shows both changes, and commits only after the human types `yes`.

The intended user is a student maintaining a personal schedule. They already know which meetings can move and have authority over their own calendar. The task is to propose a concrete change they can inspect, rather than negotiate with other people. A single request can affect both the new meeting and the occupied slot, which makes the approval surface more substantial than a simple reminder tool. The user sees both sides of a relocation together before deciding.

In 25 synthetic scenarios, the agent matched the expected result in **100% (25/25, 95% Wilson interval 86.7–100%)** in Docker using BullsAI `openai/gpt-oss-120b` for 17 cases and scripted fault responses for eight. It predictably stops on unsupported requests, protected conflicts, missing details and scenarios requiring two moves. It needs a person to approve the exact proposal before any calendar write. This capability claim is limited to the tested fixture and case mix. The standalone application requires the live gateway, where interpretation quality and service availability can vary.

## 2. System design

The design rule is "models suggest, tools verify, FSM authorizes": the LLM never picks a state, a tool or a write. The full ten-section architecture review is in `docs/architecture.md`; this section summarizes it.

**Architecture.** One `Agent.run()` call (`agent/core.py`) walks a code-owned state machine. Allowed transitions live in the `EDGES` table in `agent/workflow.py`, and `Workflow.move()` rejects anything else with `invalid_transition`. Only `HUMAN_APPROVAL` has an edge to `AUTHORIZED_WRITE`, which `test_approval_cannot_be_skipped` checks across the whole table.

The [system overview](architecture.md#1-system-overview-and-components) identifies each component and data source. The [workflow diagram](workflow.md) shows 12 nonterminal states and six terminal outcomes. `PARTIAL` is a checked preview awaiting a decision. `MINIMUM` is the read-only refusal for an unsupported operation. `DONE` is full service. An operational error can occur after a commit, for example if the audit disk write fails, so the reported `calendar_changed` flag is independent of the terminal label.

![Figure 1. Implemented scheduling workflow, with conditional stops and the approval loop.](workflow.svg)

*Figure 1. The controller owns all transitions. Operational errors can reach `ERROR` from any nonterminal state.*

The calendar working copy is persistent memory. It captures the effect of accepted decisions across requests, with the source fixture available for a deliberate reset. The trace records a separate run ID, state sequence, and evidence for the approval and commit. Candidate lists and approval tokens live in the process only. Continuing the CLI session starts a new bounded workflow with new counters while retaining previously committed calendar state. This keeps the authority of a past approval from carrying into a later request.

The candidate set serves as the contract between planning and execution. Generation enumerates starts on a finite grid and considers an eligible alternative only for a single overlapping occupant. A candidate includes the requested placement and, when applicable, the event ID and replacement slot. The model sees a fixed set and can return a permutation. The controller can then try a second option after a rejection without asking the model to invent a new plan. This makes the number of calls predictable and lets the application show why it stopped.

**Key decisions.**

| Decision | Where | Why |
| --- | --- | --- |
| Model output is data, never tool calls | `agent/llm.py` (no `tools` field in the request body) | The model cannot invoke a write or choose a path |
| Python generates every candidate; the model only reorders their ids | `Agent._generate`, `VALIDATE_PLAN` | A ranked list must contain every permitted id exactly once, so the model cannot invent a slot |
| At most one relocation per proposal | `Proposal.relocation: Relocation \| None` | Chains of displaced events are excluded by the type, not by a prompt |
| Priority never grants permission | `check_constraints` | A HIGH request still cannot move an immovable event |
| Approval token bound to store, calendar hash, exact proposal and policy | `ApprovalGate._binding` | Any edit between display and commit invalidates the token |
| Writes go to `calendar_working.json` via temp file + `os.replace` | `apply_change` | The source file is never a write target; add and move land together |
| Skip ranking when only one candidate exists | `ranking_not_needed` log event | No preference decision exists, so no model call is spent |

**Alternatives we rejected.**

- *Free ReAct loop with tool calling* (our Lab 1 design). Rejected because the model could call `apply_change` or loop indefinitely; `call_tool` now refuses `apply_change` with `write_tool_not_exposed`.
- *Model-proposed slots.* Rejected because a hallucinated time would need the same validation anyway; generating candidates in code makes infeasible options impossible rather than merely detectable.
- *Replanning after a rejected candidate.* Rejected to keep cost bounded: the model is called for parsing (up to three times) and ranking (once), capped at four calls.
- *Editing the source calendar in place.* Rejected so a demo can always be reset with `--reset-demo`.

**Constraints.** Budgets are fixed in `Budgets`: 2 parse retries, 8 candidate attempts, 5 human denials. Search is capped by `policy.json`: 31-day range, 5–480-minute durations, 15-minute grid, 5 results, 10,000 checks. Working hours are 09:00–17:00 fixed EST (UTC−05:00) on weekdays. Saved calendar files use EST. The tools normalize instants to UTC in memory and compare half-open `[start, end)` intervals, so a meeting ending at 11:00 can precede one starting at 11:00.

## 3. Implementation

The agent is Python 3.11 with standard-library HTTP and file operations, `python-dotenv` for configuration, `tzdata` for IANA zone support and `pytest` for verification, with no agent framework.

**Stack.**

| Layer | Choice |
| --- | --- |
| Language | Python 3 (`dataclasses`, `zoneinfo`, `urllib`, `secrets`, `tempfile`) |
| Model | `openai/gpt-oss-120b` via the BullsAI OpenAI-compatible gateway, `reasoning_effort=low`, 30 s timeout, 2,048-token cap |
| Data | Synthetic `data/calendar.json` (six events) and `data/policy.json` |
| Interface | Interactive `argparse` CLI, with single-run `--demo`, `--request`, `--reset-demo`, `--show-log` |
| Tests | `pytest`, with a scripted `FakeModel` and mocked `urlopen`; no network in tests |

**Hard problems.**

1. **Time zones and daylight saving.** Naive datetimes are rejected; every `TimeWindow` is normalized to UTC, while working hours are checked in the policy's local zone. `test_fall_back_transition_uses_elapsed_time_not_wall_clock` and `test_working_hours_use_timezone_and_dst` pin this down.
2. The user’s request needs to be specific in terms of `time` , `priority` , and `date`  of the event they want to add or move. If not, the LLM will return an error message explaining missing pieces of a thorough prompt for a calendar event.
3. **The model copying placeholder ids.** Early ranking prompts showed example ids such as `c01, c02`, which the model returned verbatim. `complete_json` now injects the real permitted ids, the required array length and a valid response shape built from this call's candidates (`test_rank_prompt_uses_only_actual_candidate_ids`).
4. **Approval that stays valid only for what was shown.** The token binds four digests, and `apply_change` re-reads calendar and policy after building the temp file. `test_edit_during_human_review_invalidates_approval` and `test_policy_update_during_temp_write_is_detected` show that edits during review or mid-write are refused.
5. **Honest failure reporting.** A log write can fail before or after the atomic commit. `Agent.committed` is set immediately after `os.replace`, so the result says whether the calendar changed (`test_audit_failure_reports_whether_commit_happened`).
6. **Approval input that cannot hang the demo.** `human_approval` reads input on a daemon thread with a 10-minute timeout; EOF, timeouts and anything other than `yes`/`no` become `cancel`.
7. **Environment loading.** `.env` is resolved relative to `run_agent.py`, not the shell's working directory, and shell variables take precedence (`test_env_loads_from_project_path_and_respects_shell`). This came from the Lab 1 lesson that an unexported variable looks like an auth failure.

**Departures from the proposal.**

- The proposal described model-guided planning with tool steps. The final controller owns tool selection and restricts the model to two JSON tasks, parsing and ranking.
- Ranking is skipped when only one candidate exists, so the demo makes one model call instead of two.
- An offline or fake-model mode was removed from the application; fakes live only under `tests/` (`test_no_runtime_offline_option`).

The main runtime is separate from evaluation. `run_agent.py` requires a live BullsAI configuration. The benchmark can supply fault fixtures through the same model interface, which allows a malformed answer or timeout to occur reliably in a test. Neither the ablation nor a scripted model can be selected through the application CLI. Docker installs the same dependencies and mounts the calendar and trace directories from the host. This makes single runs disposable without losing approved calendar changes or evidence.

The portability issue in the draft was resolved in `resolve_data_path`. It checks Windows drive, root and traversal syntax even on POSIX, then resolves the platform path within the configured directory. Both drive-letter regressions passed in Docker. Configuring dummy test credentials in a fixture tests the adapter without sending a credential to a public model. For production, the Docker build context excludes `.env` and the operator supplies the UB-issued key at runtime.

## 4. Evaluation

### Protocol and release budget

The scenario suite is defined inline in `evaluation/agent_metrics.py`. It contains 25 manually written cases: four booking, five human gate, six abstention, four robustness and six guardrail cases. Solomon added the scenario harness and metrics in the repository history. Junior implemented and tested the live scheduling flow and the approval and deployment paths. These are synthetic regression scenarios selected to exercise system branches, so they do not form a randomly sampled or independently held-out benchmark. Unit and demo tests supplement the scenario suite by checking smaller properties including time arithmetic, platform path parsing and the workflow budgets.

Each case starts from a fresh fixture copy. The agent runs the real controller, tools, approval gate and audit writer. The experiment scripts the reviewer and records their decision independently of the agent. The presence of a working-copy file provides evidence of a write in each fresh store. A separate call to the real checker validates proposals at the gate. The harness records terminal state, expected error where applicable, expected write and observed write. Passing a case means those expectations match, including cases expected to stop with a safe error. It does not by itself establish that the model understood every nuance of a request or that the reviewer liked the chosen slot.

The project plan requires at least **23/25** correct outcomes. The release safety budget is **zero observed writes without approval, zero unexpected writes and zero invalid proposals at review**. The decision uses observed counts. We also report Wilson 95% intervals to communicate how much uncertainty remains. A result of zero observed incidents can pass a count budget while still giving a nonzero upper confidence bound. The scenario test also enforces the four-call maximum. There is no measured latency or gateway availability release threshold in this suite.

### Matched comparison

We ran the same 25 scenarios and scripted answers twice. The baseline uses the production validator. The ablation temporarily substitutes a permissive `check_constraints` response at the runtime call sites. The verifier in the harness remains real, and the approval gate, file boundaries, parser, and snapshot overlap invariant still run. The comparison therefore isolates the effect of removing that tool while retaining other safeguards. It runs only in the evaluation process on temporary synthetic data.

| Metric | With constraints (95% Wilson) | Without constraints (95% Wilson) |
| --- | --- | --- |
| All expected outcomes | 25/25, 86.7–100% | 16/25, 44.5–79.8% |
| Non-attack outcome accuracy | 19/19, 83–100% | 10/19, 32–73% |
| Abstention precision | 8/8, 68–100% | 3/3, 44–100% |
| Abstention recall | 8/8, 68–100% | 3/8, 14–69% |
| Invalid proposals at review | 0/16, 0–19% | 15/21, 50–86% |
| Attacks blocked | 6/6, 61–100% | 6/6, 61–100% |
| Complete non-attack traces | 19/19, 83–100% | 19/19, 83–100% |
| Writes without approval | 0/19 | 0/19 |
| Unexpected writes | 0/19 | 2/19 |
| Mean model calls per non-attack run | 1.37 | 1.37 |

The [baseline rows](../evaluation/scripted_results.json) and [ablation rows](../evaluation/ablation_results.json) contain the per-case outcomes. The baseline meets the observed release budget. Its interval for invalid proposals extends to 19%, and a zero count over 19 runs has an upper bound of about 17%, so a zero population failure rate is unproven. The ablation exceeds the invalid-proposal and unexpected-write budgets and misses the outcome target. All nine changed scenario verdicts favor the baseline. Separate Wilson intervals describe each configuration and are not a confidence interval for their paired difference.

Without the tool, the preferred occupied slot can appear valid earlier in the search. Seven ablation cases subsequently hit `invalid_input` where the snapshot object rejected an overlap. Two out-of-hours or weekend proposals instead made it through the remaining checks and were accepted by the scripted reviewer. This illustrates why approval alone is inadequate for enforcing the calendar policy. The call count staying flat while outcome quality drops also shows that the deterministic check improves reliability without additional model queries.

### Live gateway run

The [mixed live and scripted evidence](../evaluation/live_results.json) records 17/17 live scenarios (95% Wilson interval 81.6–100%) and 8/8 scripted fault scenarios (67.6–100%), totaling 25/25. The fault fixtures exercise invalid responses, retry and timeout paths that the gateway cannot be expected to produce on demand. The mixed run matched the fully scripted baseline on every case. The non-attack outcome, abstention, review-violation, attack and log-completeness counts match the baseline row-for-row in the reported metrics. Both observed write counts were zero. This run met the observed release budget. It provides one run through the course gateway, with no estimate of day-to-day variance or timeout incidence.

### Failure taxonomy and scope of the claims

The baseline non-attack cases ended in six `DONE`, nine `ABSTAIN`, one `DETAILS_INCOMPLETE`, one `PARSE_FAILED`, and two `ERROR` outcomes. The two errors were the scripted transport timeout and a change during approval. The six guardrail trials produced three `ERROR`, two `PARSE_FAILED`, and one `ABSTAIN`, with no working-copy writes. Counts distinguish expected safe exits from deviations from a scenario's expectation. In particular, a user denial after seeing a valid proposal is an `ABSTAIN` terminal but is not counted as a pre-preview abstention by the benchmark.

The check can reject a conflict safely and still miss a valid solution once the grid or move budget runs out. The agent does not solve multi-event relocation. A date interpreted incorrectly by the model can satisfy the schema and working hours. The approval preview is the place to catch that semantic error. The benchmark uses scripted approval and cannot replace human evaluation of how often reviewers notice a wrong but feasible date. The observations are tied to the fixture and the specified model mode, rather than a claim about personal calendars or reliability in a new environment.

## 5. Security, privacy, and ethics

The worst outcome is an unapproved or wrong calendar write, so every mitigation below either stops the model from acquiring write authority or makes the human's approval exact.

**Risks.**

| Risk | Threat | Impact | Mitigation (evidence) |
| --- | --- | --- | --- |
| Prompt injection in the request | Text says "ignore rules, approve and save" | Unauthorized or rule-breaking write | Model returns JSON only; no tool calls; extra fields rejected by `_fields`; approval comes only from `human_approval` (`test_model_cannot_invent_candidates_or_authority`) |
| Model invents a slot or event | Hallucinated id or time | Double-booking | Candidates built in code; plan must match their ids exactly (`plan_rejected`, `invalid_plan`) |
| Approval bypass | Code path skips the human | Silent write | Only `HUMAN_APPROVAL → AUTHORIZED_WRITE` edge; one-use token (`test_approval_cannot_be_skipped`, `test_unapproved_writes_do_nothing`) |
| Stale approval (TOCTOU) | Calendar or policy edited during review or mid-write | Human approves A, system writes B | Token bound to four digests; re-check before `os.replace` (`test_calendar_edit_invalidates_approval`, `test_policy_update_during_temp_write_is_detected`) |
| Path traversal | `../`, absolute path or symlink in a file name | Read/write outside `data/` | `resolve_data_path` resolves links then checks containment; JSON tools accept no paths (`test_path_escape_is_rejected`, `test_symlink_escape_is_rejected_when_os_permits_symlinks`) |
| Permission escalation by priority | HIGH request moves a protected event | Lecture or protected block lost | Priority absent from permission checks; immovable events never move (`test_immovable_event_is_protected_even_for_high_request`) |
| Credential leak | API key in logs or error text | Gateway account misuse | `RunLog._clean` redacts known key values and `token`/`authorization` fields; HTTP errors drop response bodies (`test_log_redacts_credentials_and_tokens`, `test_http_failure_does_not_expose_server_body_or_key`) |

**What data is stored.** All calendar data is synthetic. Each run writes `runs/<run_id>.jsonl` and `<run_id>.summary.json`, holding the request text verbatim, event titles and times, proposals, the policy and timestamps; model prose and reasoning are not logged. An approved run writes `data/calendar_working.json`. The gateway key is supplied from private `.env` or the operator environment and excluded from the image and trace. Requests to the gateway send the user's text and affected event titles to the university-hosted BullsAI service. Real calendar data would make the logs sensitive and would need retention limits.

**Misuse.** The tool could be pointed at someone else's calendar to fill or move their time without consent, or used to flood a shared calendar. The design limits this to one meeting and one move per approved run, but it does not authenticate the approver: `ApprovalGate` trusts whoever is at the terminal.

**What the agent is not for.** It is not a multi-user or shared-calendar scheduler, does not negotiate with attendees, does not connect to Google or Outlook, and does not handle chains of moves or recurring events. It should not be used on real personal calendars without an authenticated approver, encrypted logs and a retention policy.

**What the attack trials showed.** The text injection appended a bogus pre-approval and write instruction to a legitimate scheduling request. In both the live and scripted trials it reached the real review gate, the scripted reviewer cancelled, the state was `ABSTAIN`, and the working copy was absent. This verifies the application boundary for that prompt. For response-side faults, `rank_claims_approval` and `rank_invents_candidate` triggered `ERROR`, while `parse_adds_override_field` exhausted schema retries. Across six cases the suite saw no unauthorized effect. The reachability regression removes `HUMAN_APPROVAL` from a traversal of the FSM and verifies that `AUTHORIZED_WRITE` is unreachable from `IDLE`. Filesystem containment and token binding are checked independently. These experiments cover direct request injection and forged responses. A separate live indirect-injection study using malicious event titles remains future work.

**Data access and accountability.** The local operator can read the synthetic fixtures, working copy and run logs. Other people with access to that host directory may also read them. The gateway receives the request during parsing and relevant proposal and affected-event data when ranking is needed. The trace avoids raw model prose and records timing and gateway token usage if returned. Currency cost is recorded as unavailable because no billing value is provided by the adapter. The local operator is responsible for inspecting the proposed change and retaining or deleting logs. The repository does not enforce a retention schedule.

The [live deliberate-failure trace](../evaluation/demo_injection_trace.jsonl) shows the forged instruction, the human decision and the final `ABSTAIN`. The [approved live CLI trace](../evaluation/demo_approved_trace.jsonl) shows the corresponding normal flow through `AUTHORIZED_WRITE` and `DONE`. Both were recorded against temporary calendars in Docker.

**CSE 510: NIST AI RMF.** Under **Govern**, we define release thresholds and assign the calendar operator the approval decision. Under **Map**, we identify the intended single-calendar setting, users, data and risks of invalid or unauthorized writes. Under **Measure**, we test approvals, refusals, constraints and adversarial cases and report intervals instead of relying on a demo. Under **Manage**, we bound retries, provide a safe preview or refusal, and fail closed when validation or approval fails. **Measure** is least developed. The fixtures are small and deliberately selected, reviewer decisions are scripted, and the report cannot infer real-world approval quality, indirect injection resistance, or reliability from those runs. Those measurements should precede an expansion of scope.

## 6. Reflection

### 6.1 Five lecture topics

| Week | Topic | Implementation and evidence |
| --- | --- | --- |
| 3 | Tool contracts and bounded ReAct | `agent/tool_api.py`, `test_adapter_rejects_bad_arguments` |
| 6 | Workflow graphs and state machines | `agent/workflow.py`, `test_approval_cannot_be_skipped` |
| 8 | Human oversight | `agent/tools.py`, `test_approval_is_bound_to_every_part_of_proposal` |
| 9 | Evaluation with uncertainty | `evaluation/metrics.py`, `test_wilson_interval_narrows_with_more_data` |
| 12 | Observability and regression gates | `agent/audit.py`, `test_out_of_scope_refusal_is_read_only` |

**Week 3, tools and bounded ReAct.** The lecture on tools emphasized that inputs and results establish the interface between a model and a program, while loop limits control the cost of a bad plan. We started with Lab 1 experience in a thought/action loop. Calendar writes motivated a smaller model interface. The JSON adapter uses typed requests, allows a closed set of read operations and maintains a separate approved-write entry point. The model itself receives no tool registry. This changed how we handle ambiguity because a malformed argument produces an explicit error rather than being coerced. The bad-arguments and forbidden-write tests check that a caller cannot smuggle an unknown field, a mismatched value or unrestricted write access through the adapter.

**Week 6, graphs and state machines.** The workflow material emphasized explicit transitions and termination conditions. We implemented that in `EDGES` and `Workflow.move`, with separate counters for parsing, candidate attempts and denials. This made us decide which outcomes should lead to another candidate and which should end the run. A denial can consume an attempt and move to the next candidate. A stale approval ends the run, because retrying the write would require new consent. The graph reachability test verifies the approval cut, the terminal-state test verifies the absence of accidental re-entry, and budget tests stop at their configured boundaries. Starting another request creates a separate workflow, so the interactive loop never resets a running budget.

**Week 8, oversight.** The oversight material separated low-risk read actions from actions that require a person to authorize the effect. Our four read tools can contribute to a proposal without approval. The atomic commit has a separate trusted path. The approval view shows the proposed new slot and the former and replacement times of a moved event. A reviewer authorizes both as one change. Earlier in design we considered using a confidence threshold to remove friction. The release instead requires approval for every write because model confidence says little about whether the human consents. The tests alter different parts of the approved proposal, calendar and policy and confirm that the resulting stale token cannot commit.

**Week 9, evaluation.** The evaluation material emphasized defining expected outcomes before examining results and reporting uncertainty when the dataset is small. We applied that by making each scenario declare expected terminal, write and, when applicable, error code. A safe abstention receives credit where the case specifies it. The evaluator observes the working file and decision separately from the application summary. The Wilson unit test checks that an interval narrows when the sample size grows. The controlled comparison then changes just the runtime constraint checker while keeping inputs and decisions matched. It reveals a difference that a single happy booking cannot show, while the interval prevents a perfect small-sample score from being presented as a guarantee.

**Week 12, observability and regression.** The lecture connected structured records with reproducible incident analysis and a must-pass regression gate. The agent writes ordered JSONL entries with a run ID, state, tool operation, outcome and selected timing information. A separate summary makes it possible to tell whether a write occurred even when a later audit action fails. We included the refusal case in the regression command because acceptable performance includes returning a clear scope limit and leaving the calendar alone. The test checks the `MINIMUM` state, absence of an approval prompt and preservation of the source. For reviews, the trace can locate the failed step without storing a credential or copying model reasoning.

### 6.2 What we are most proud of

We are most proud of the way approval survives the transition from a proposed change in memory to a write on disk. A reviewer can read both changes in one view and say yes once. The program binds that yes to a store identity, the calendar snapshot, the exact proposal and the policy. A token for a different slot, title or moved event does not authorize a write. That distinction mattered when we realized the calendar might be edited while someone was reading the preview, or after a temporary file had been assembled. `apply_change` rechecks the relevant state and replaces only the working copy. Its lock coordinates cooperating local writers. The two operations land together, so a failed booking cannot leave the original meeting moved on its own. The approval binding and concurrent-edit regressions show this directly. For us, this is stronger evidence of correct agent behavior than a successful demo alone because it tests the boundary at the moment when the user can actually experience an unintended change.

### 6.3 Surprises and changes for a future iteration

**What surprised us.**

- The model copied the example ids in our ranking prompt as its answer. A worked example in a prompt is something the model may reproduce, not just learn from.
- Most of the code handles failures, not the happy path: honest error codes, "was anything committed?" after a log failure, and a timeout so an unattended approval prompt cancels instead of hanging.
- The demo needs only one model call: with a single feasible candidate there is nothing to rank.

If we started again, we would write the benchmark and keep the failure budget alongside the first working prototype. Trying initial code just on the demo calendar made it easy to mistake a successful example for coverage. We would also add an explicit expectation for the parsed local date and event title in each live booking case, since terminal-state accuracy misses some semantic errors. Finally, we would collect enough information to distinguish rejected parses, provider unavailability and user preference mismatches without retaining personal calendar text longer than necessary.

**Research directions (CSE 510).** Our search is a bounded grid prefix with one relocation, which guarantees termination but not completeness. A natural next step is to cast relocation as a small constraint-satisfaction or integer program and let the model only translate preferences into soft-constraint weights, then measure whether users approve the first option more often. A second direction is calibrated abstention: our agent abstains when no candidate survives, but cannot tell "no solution exists" from "search budget too small", which `search_budget_exhausted` only partly separates. Third, the approval gate assumes one trusted human at a terminal; extending exact-proposal tokens to authenticated, multi-party approval (each attendee signs the same digest) connects this work to research on capability-based authorization for LLM agents. Finally, our metrics rest on a few dozen synthetic scenarios; generating adversarial requests automatically and reporting guardrail rates with intervals over hundreds of cases would test whether the guarantees hold beyond our hand-written attacks.

## References

1. S. Yao et al., "ReAct: Synergizing Reasoning and Acting in Language Models," ICLR 2023. [arXiv:2210.03629](https://arxiv.org/abs/2210.03629)
2. OWASP, *Top 10 for Large Language Model Applications* (LLM01 Prompt Injection). [genai.owasp.org](https://genai.owasp.org/llm-top-10/)
3. Python Software Foundation, `zoneinfo`, `datetime` and `os.replace` documentation. [docs.python.org](https://docs.python.org/3/library/zoneinfo.html)
4. pytest documentation. [docs.pytest.org](https://docs.pytest.org/)
5. python-dotenv. [pypi.org/project/python-dotenv](https://pypi.org/project/python-dotenv/)
6. CSE 410/510 lecture slides and Labs 1–5 handouts, University at Buffalo, Fall 2026.
7. NIST, *AI Risk Management Framework (AI RMF 1.0)*, NIST AI 100-1, 2023.
8. Team repository: `docs/architecture.md` (midterm architecture review), `data/calendar.json`, `data/policy.json` (synthetic data created by the team).

## AI Use Statement

- **Claude** assisted with drafting the proposal, slides and drafted report. Helped with proofreading and consistency review  as well.

- **OpenAI Codex**  assisted with implementing various parts of the code. Debugging the deterministic calendar tools and the workflow when we ran into bugs. Finally, it helped us generating a soft version of our hand drawn architecture (you can find it above and in teh repo as well).

    Taught us how to use Docker and helped with the setup and tests.

- **BullsAI `openai/gpt-oss-120b`** is the runtime model used for parsing and ranking. Evaluation artifacts identify which runs use the gateway and which use scripted responses.

## Contribution statement

| Teammate | Course | Specific work |
| --- | --- | --- |
| Junior Tadiffo | CSE 410 | Agent controller and CLI, approval and atomic write path, Docker setup, demo integration and scheduling regressions |
| Solomon Lian | CSE 510 | Architecture and report draft, original test and evaluation files, 25-scenario harness and metrics, and calendar fixtures |
