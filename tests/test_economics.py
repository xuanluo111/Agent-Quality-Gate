import pytest

from src.engine.economics import cost_metrics, cost_threshold_reasons
from src.models.schema import AttemptResult
from tests.conftest import make_result


def costed(case_id="c1", passed=True, tokens=100, latency=100.0, rounds=2, calls=1):
    return make_result(
        case_id=case_id,
        passed=passed,
        strict_passed=passed,
        target_token_cost=tokens,
        latency_ms=latency,
        round_count=rounds,
        tool_call_count=calls,
    )


def test_cost_metrics_charge_failed_tasks_to_successful_task():
    metrics = cost_metrics([costed(tokens=100, latency=100), costed("failed", False, 300, 300)])
    assert metrics["tokens_per_success"] == 400
    assert metrics["latency_per_success_ms"] == 400
    assert metrics["rounds_per_success"] == 4
    assert metrics["tool_calls_per_success"] == 2
    assert metrics["latency_p50_ms"] == 200
    assert metrics["latency_p95_ms"] == 300


def test_cost_metrics_use_attempt_latency_for_percentiles():
    result = costed(tokens=200, latency=30)
    result.attempts = [
        AttemptResult(attempt=1, passed=True, strict_passed=True, latency_ms=10),
        AttemptResult(attempt=2, passed=True, strict_passed=True, latency_ms=20),
    ]
    metrics = cost_metrics([result])
    assert metrics["latency_p50_ms"] == 15
    assert metrics["latency_p95_ms"] == 20
    assert metrics["latency_per_success_ms"] == 30


def test_legacy_missing_cost_stays_unknown_instead_of_zero():
    metrics = cost_metrics([make_result()])
    assert metrics["cost_samples"] == 1
    assert metrics["tokens_per_success"] is None
    assert metrics["latency_p95_ms"] is None
    assert metrics["cost_cases"][0]["target_token_cost"] is None


@pytest.mark.parametrize(
    "threshold_key,metric_key",
    [
        ("max_tokens_per_success", "tokens_per_success"),
        ("max_latency_per_success_ms", "latency_per_success_ms"),
        ("max_latency_p95_ms", "latency_p95_ms"),
        ("max_rounds_per_success", "rounds_per_success"),
        ("max_tool_calls_per_success", "tool_calls_per_success"),
    ],
)
def test_cost_threshold_boundary_is_inclusive(threshold_key, metric_key):
    metrics = cost_metrics([costed()])
    assert metrics[metric_key] is not None
    assert cost_threshold_reasons(metrics, {threshold_key: metrics[metric_key]}) == []
    reasons = cost_threshold_reasons(metrics, {threshold_key: metrics[metric_key] - 0.01})
    assert len(reasons) == 1 and "ERS 成本红线" in reasons[0]


def test_no_cost_threshold_means_no_cost_verdict():
    assert cost_threshold_reasons(cost_metrics([costed()]), {}) == []


def test_configured_threshold_without_cost_evidence_fails_closed():
    reasons = cost_threshold_reasons(cost_metrics([]), {"max_tokens_per_success": 100})
    assert "无可信成本样本" in reasons[0]


def test_zero_success_does_not_fabricate_infinite_ers():
    metrics = cost_metrics([costed(passed=False)])
    assert metrics["tokens_per_success"] is None
    assert cost_threshold_reasons(metrics, {"max_tokens_per_success": 100}) == []
