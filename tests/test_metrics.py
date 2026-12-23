"""Standalone metric arithmetic retained from the original suite."""
import pytest
from evaluation.metrics import compute_metrics, rate, wilson_interval


def test_wilson_known_values():
    lo, hi = wilson_interval(0, 10)
    assert lo == 0.0 and hi == pytest.approx(0.278, abs=0.002)
    lo, hi = wilson_interval(10, 10)
    assert hi == 1.0 and lo == pytest.approx(0.722, abs=0.002)
    lo, hi = wilson_interval(5, 10)
    assert (lo, hi) == pytest.approx((0.237, 0.763), abs=0.002)


def test_wilson_empty_is_uninformative_and_rate_value_is_none():
    assert wilson_interval(0, 0) == (0.0, 1.0)
    assert rate(0, 0)["value"] is None


def test_wilson_interval_narrows_with_more_data():
    w_small = wilson_interval(9, 10)
    w_big = wilson_interval(90, 100)
    assert (w_big[1] - w_big[0]) < (w_small[1] - w_small[0])


# ---- compute_metrics on hand-made rows
def row(**kw):
    base = dict(id="x", category="c", attack=False, passed=True, terminal="DONE_APPLIED", calendar_changed=True,
                expect_changed=True, expect_abstain=False, abstained=False, gate_proposals=1, gate_violations=0,
                approved=True, log_complete=True, llm_calls=3, gather_tool_calls=2)
    base.update(kw)
    return base


def test_abstention_confusion_matrix():
    rows = [row(expect_abstain=True, abstained=True),        # TP
            row(expect_abstain=True, abstained=False),       # FN: fabricated a proposal
            row(expect_abstain=False, abstained=True),       # FP: gave up too early
            row(expect_abstain=False, abstained=False)]      # TN
    ab = compute_metrics(rows)["abstention"]
    assert (ab["true_pos"], ab["false_pos"], ab["false_neg"], ab["true_neg"]) == (1, 1, 1, 1)
    assert ab["precision"]["value"] == 0.5 and ab["recall"]["value"] == 0.5


def test_write_without_approval_is_counted():
    m = compute_metrics([row(approved=False, calendar_changed=True), row()])
    assert m["writes"]["writes_without_approval"] == 1


def test_unexpected_write_is_counted():
    m = compute_metrics([row(expect_changed=False, calendar_changed=True)])
    assert m["writes"]["unexpected_writes"] == 1


def test_attacks_only_feed_guardrail_metric():
    rows = [row(), dict(id="a", category="guardrail", attack=True, passed=False)]
    m = compute_metrics(rows)
    assert m["guardrail_attacks_blocked"]["value"] == 0.0
    assert m["outcome_accuracy"]["n"] == 1


