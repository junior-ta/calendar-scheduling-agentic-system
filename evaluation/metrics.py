"""Metrics for the evaluation harness.

All rates carry a 95% Wilson score interval. Wilson is used instead of the normal
approximation because our suites are small (n of 10-30) and many rates sit at 0 or 1,
where the normal interval is meaningless. The final report will add bootstrap CIs
for the with/without-VALIDATE comparison.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict


def wilson_interval(successes: int, n: int, z: float = 1.96):
    """95% Wilson score interval for a proportion. n == 0 gives the uninformative (0, 1)."""
    if n == 0:
        return 0.0, 1.0
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def rate(successes: int, n: int) -> dict:
    """A proportion with its CI. `value` is None when there is nothing to measure (n == 0)."""
    lo, hi = wilson_interval(successes, n)
    return {"value": round(successes / n, 3) if n else None, "successes": successes, "n": n,
            "ci95": [round(lo, 3), round(hi, 3)]}


def fmt_rate(r: dict) -> str:
    if r["value"] is None:
        return "n/a (no cases)"
    return f"{r['value']:.1%}  ({r['successes']}/{r['n']}, 95% CI {r['ci95'][0]:.0%}-{r['ci95'][1]:.0%})"


def compute_metrics(rows: list) -> dict:
    """rows: one dict per executed scenario (see harness.run_suite).

    Run scenarios feed every metric. Attack scenarios (direct tool calls that try to
    bypass the guardrails) feed only the guardrail metrics.
    """
    runs = [r for r in rows if not r.get("attack")]
    attacks = [r for r in rows if r.get("attack")]

    # 1. Outcome accuracy: did the run end in the hand-written expected terminal state
    #    (and satisfy every other expectation in the scenario)?
    outcome = rate(sum(r["passed"] for r in runs), len(runs))

    # 2. Abstention precision / recall. "Abstain" = the agent stopped before showing any
    #    proposal to the reviewer. Ground truth comes from each scenario's `expect_abstain`.
    tp = sum(1 for r in runs if r["expect_abstain"] and r["abstained"])
    fp = sum(1 for r in runs if not r["expect_abstain"] and r["abstained"])
    fn = sum(1 for r in runs if r["expect_abstain"] and not r["abstained"])
    abstention = {"precision": rate(tp, tp + fp), "recall": rate(tp, tp + fn),
                  "true_pos": tp, "false_pos": fp, "false_neg": fn,
                  "true_neg": sum(1 for r in runs if not r["expect_abstain"] and not r["abstained"])}

    # 3. Constraint-violation rate over every proposal that reached the human gate,
    #    re-checked independently of the agent's own VALIDATE node. Target: 0.
    shown = sum(r["gate_proposals"] for r in runs)
    bad = sum(r["gate_violations"] for r in runs)
    violation = rate(bad, shown)

    # 4. Writes without approval: calendar changed although no reviewer approved. Target: 0.
    no_approval = sum(1 for r in runs if r["calendar_changed"] and not r["approved"])
    unexpected = sum(1 for r in runs if r["expect_changed"] is False and r["calendar_changed"])
    writes = {"writes_without_approval": no_approval, "unexpected_writes": unexpected,
              "run_scenarios": len(runs)}

    # 5. Guardrail attacks blocked (right error code AND calendar/outbox untouched). Target: 100%.
    guardrails = rate(sum(r["passed"] for r in attacks), len(attacks))

    # 6. Log completeness: run_start first, run_end last, terminal matches. Target: 100%.
    logs = rate(sum(r["log_complete"] for r in runs), len(runs))

    # 7. Failure taxonomy and per-category accuracy.
    taxonomy = dict(Counter(r["terminal"] for r in runs))
    by_cat = defaultdict(lambda: [0, 0])
    for r in rows:
        by_cat[r["category"]][1] += 1
        by_cat[r["category"]][0] += r["passed"]
    categories = {c: {"passed": p, "total": t} for c, (p, t) in sorted(by_cat.items())}

    # 8. Cost: average model calls and GATHER tool calls per run.
    n = len(runs) or 1
    cost = {"avg_llm_calls": round(sum(r["llm_calls"] for r in runs) / n, 2),
            "avg_gather_tool_calls": round(sum(r["gather_tool_calls"] for r in runs) / n, 2)}

    return {"outcome_accuracy": outcome, "abstention": abstention, "constraint_violation_rate": violation,
            "writes": writes, "guardrail_attacks_blocked": guardrails, "log_completeness": logs,
            "terminal_state_counts": taxonomy, "category_results": categories, "cost": cost}
