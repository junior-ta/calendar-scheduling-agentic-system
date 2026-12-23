# Reproducing the evaluation

Run these from the repository root with the project Python dependencies installed.
For Docker equivalents see the root README. Export to a new filename to retain
the submitted evidence.

```text
python -m evaluation.agent_metrics --output evaluation/results/scripted.json
python -m evaluation.agent_metrics --ablation --output evaluation/results/ablation.json
python -m evaluation.agent_metrics --live --output evaluation/results/live.json
python -m pytest -q tests demo/test_cases.py evaluation/agent_metrics.py
```

Create `evaluation/results/` first for native runs. Every case starts with a
fresh synthetic calendar in a temporary directory. `agent_metrics.py` contains
all 25 fixtures and their expected outcomes. The live configuration uses the
root `.env` locally or the runtime environment in Docker. It reports which
rows used BullsAI and which use scripted model responses. Approver decisions
are scripted in all benchmark configurations.

`scripted_results.json` and `ablation_results.json` record the matched comparison.
`live_results.json` records the Docker run with 17 BullsAI cases and eight
scripted fault cases. Both the full scripted and mixed live runs passed 25/25.
`demo_approved_trace.jsonl` and `demo_injection_trace.jsonl` show the live CLI
booking and deliberate cancellation on disposable calendar data.
The ablation replaces the runtime `check_constraints` calls in the two modules
that use them. The independent evaluator retains the real checker. The
experiment preserves approval, schema checks and the calendar snapshot's overlap
invariant. Run the ablation only via the evaluation command.

The release gate requires at least 23/25 expected outcomes, zero writes without
approval, zero unexpected writes, and zero invalid proposals at the review gate.
Intervals describe uncertainty in this small suite. The zero targets are
observed-count gates and do not establish a zero population failure rate.
