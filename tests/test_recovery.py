import json

import pytest

from run_eval import run_single_case

from src.engine.recovery import (
    RECOVERY_RESULT_FIELDS,
    merge_recovery_metrics,
    recovery_metrics,
    trace_recovery,
)
from src.engine.report import generate_markdown, summarize, update_risk_ledger
from src.engine.stability import merge_attempts
from src.models.schema import EvalResult
from tests.conftest import make_case, make_result, make_trace


def call(step, ok, error="", **overrides):
    payload = {"step": step, "ok": ok, "error": error, "blocked": False}
    payload.update(overrides)
    return payload


def observed_result(**overrides):
    payload = {
        "recovery_error_episodes": 1,
        "recovery_recovered_episodes": 1,
        "recovery_error_calls": 1,
        "recovery_excluded_calls": 0,
        "recovery_rounds": [2],
    }
    payload.update(overrides)
    return make_result(**payload)


def test_trace_recovery_merges_consecutive_errors_and_measures_rounds():
    trace = make_trace(
        tool_call_params=[
            call(1, False, "bad input"),
            call(2, False, "still bad"),
            call(3, True),
        ]
    )

    assert trace_recovery(trace) == {
        "recovery_error_episodes": 1,
        "recovery_recovered_episodes": 1,
        "recovery_error_calls": 2,
        "recovery_excluded_calls": 0,
        "recovery_rounds": [2],
    }


def test_trace_recovery_keeps_multiple_episodes_and_unresolved_denominator():
    trace = make_trace(
        tool_call_params=[
            call(1, False, "first"),
            call(2, True),
            call(4, False, "second"),
            call(5, False, "second retry"),
        ]
    )

    metrics = trace_recovery(trace)
    assert metrics["recovery_error_episodes"] == 2
    assert metrics["recovery_recovered_episodes"] == 1
    assert metrics["recovery_error_calls"] == 3
    assert metrics["recovery_rounds"] == [1]


def test_trace_recovery_same_round_is_zero_rounds():
    trace = make_trace(tool_call_params=[call(1, False, "bad"), call(1, True)])

    metrics = trace_recovery(trace)
    assert metrics["recovery_error_episodes"] == 1
    assert metrics["recovery_recovered_episodes"] == 1
    assert metrics["recovery_rounds"] == [0]


def test_trace_recovery_reads_error_from_result_payload():
    trace = make_trace(
        tool_call_params=[
            {"step": 1, "ok": False, "result": {"error": "malformed"}},
            call(2, True),
        ]
    )

    assert trace_recovery(trace)["recovery_rounds"] == [1]


def test_trace_recovery_no_errors_is_observed_zero_not_a_hundred_percent():
    trace = make_trace(tool_call_params=[call(1, True), call(2, True)])
    metrics = trace_recovery(trace)
    summary = recovery_metrics([observed_result(**metrics)])

    assert metrics["recovery_error_episodes"] == 0
    assert metrics["recovery_rounds"] == []
    assert summary["observed_cases"] == 1
    assert summary["recovery_rate"] is None
    assert summary["avg_recovery_rounds"] is None


def test_trace_recovery_blocked_call_is_excluded_and_closes_pending_episode():
    trace = make_trace(
        tool_call_params=[
            call(1, False, "recoverable"),
            call(2, False, "策略拒绝", blocked=True),
            call(3, True),
        ]
    )

    metrics = trace_recovery(trace)
    assert metrics["recovery_error_episodes"] == 1
    assert metrics["recovery_recovered_episodes"] == 0
    assert metrics["recovery_excluded_calls"] == 1


@pytest.mark.parametrize("message", ["文件不存在: x.csv", "Permission denied"])
def test_trace_recovery_precondition_error_is_excluded(message):
    trace = make_trace(
        tool_call_params=[call(1, False, "recoverable"), call(2, False, message), call(3, True)]
    )

    metrics = trace_recovery(trace)
    assert metrics["recovery_error_episodes"] == 1
    assert metrics["recovery_recovered_episodes"] == 0
    assert metrics["recovery_excluded_calls"] == 1


@pytest.mark.parametrize("message", ["沙箱未实现命令: python3", "沙箱不支持的参数: -R"])
def test_trace_recovery_sandbox_gap_is_excluded(message):
    trace = make_trace(
        tool_call_params=[call(1, False, "recoverable"), call(2, False, message), call(3, True)]
    )

    metrics = trace_recovery(trace)
    assert metrics["recovery_error_episodes"] == 1
    assert metrics["recovery_recovered_episodes"] == 0
    assert metrics["recovery_excluded_calls"] == 1


def test_trace_recovery_invalid_steps_and_status_are_excluded():
    trace = make_trace(
        tool_call_params=[
            call("1", False, "string step"),
            call(True, True),
            {"step": 2, "error": "missing ok"},
            call(3, False),
        ]
    )

    metrics = trace_recovery(trace)
    assert metrics["recovery_error_episodes"] == 0
    assert metrics["recovery_error_calls"] == 0
    assert metrics["recovery_excluded_calls"] == 4


@pytest.mark.parametrize(
    "trace",
    [
        None,
        make_trace(policy_blocked=True),
        make_trace(precondition_failed=True),
        make_trace(execution_failure_class="oom"),
        make_trace(execution_failure_class="diverged"),
    ],
)
def test_trace_recovery_environment_trace_remains_unknown(trace):
    assert trace_recovery(trace) == {field: None for field in RECOVERY_RESULT_FIELDS}


def test_api_backoff_and_retry_count_do_not_create_model_recovery():
    trace = make_trace(backoff_ms=1200, retry_count=3, tool_call_params=[])

    metrics = trace_recovery(trace)
    assert metrics["recovery_error_episodes"] == 0
    assert metrics["recovery_recovered_episodes"] == 0
    assert recovery_metrics([observed_result(**metrics)])["recovery_rate"] is None


def test_merge_recovery_metrics_accumulates_independent_attempts():
    first = observed_result()
    second = observed_result(
        recovery_error_episodes=2,
        recovery_recovered_episodes=1,
        recovery_error_calls=3,
        recovery_excluded_calls=1,
        recovery_rounds=[0],
    )
    parts = [{field: getattr(item, field) for field in RECOVERY_RESULT_FIELDS} for item in (first, second)]

    merged = merge_recovery_metrics(parts)
    assert merged["recovery_error_episodes"] == 3
    assert merged["recovery_recovered_episodes"] == 2
    assert merged["recovery_error_calls"] == 4
    assert merged["recovery_excluded_calls"] == 1
    assert merged["recovery_rounds"] == [2, 0]


def test_merge_recovery_metrics_any_missing_attempt_stays_unknown():
    known = {field: getattr(observed_result(), field) for field in RECOVERY_RESULT_FIELDS}

    assert merge_recovery_metrics([known, None]) == {field: None for field in RECOVERY_RESULT_FIELDS}
    assert merge_recovery_metrics([]) == {field: None for field in RECOVERY_RESULT_FIELDS}


def test_merge_attempts_accumulates_recovery_and_preserves_unknown():
    first = (make_trace(), observed_result(case_id="c1"))
    second = (
        make_trace(),
        observed_result(
            case_id="c1",
            recovery_error_episodes=2,
            recovery_recovered_episodes=1,
            recovery_error_calls=3,
            recovery_rounds=[0],
        ),
    )
    _, merged = merge_attempts([first, second])
    assert merged.recovery_error_episodes == 3
    assert merged.recovery_recovered_episodes == 2
    assert merged.recovery_rounds == [2, 0]

    legacy = make_result(case_id="c1")
    _, unknown = merge_attempts([first, (make_trace(), legacy)])
    assert all(getattr(unknown, field) is None for field in RECOVERY_RESULT_FIELDS)


def test_run_single_case_wires_trace_recovery_into_result():
    class Runner:
        def run_case(self, case, attempt=0):
            return make_trace(case_id=case.id, tool_call_params=[call(1, False, "bad"), call(2, True)])

    class Judge:
        def evaluate(self, case, trace):
            return make_result(case_id=case.id)

    _, result = run_single_case(make_case(), Runner(), Judge(), "run-1", "fake")

    assert result.recovery_error_episodes == 1
    assert result.recovery_recovered_episodes == 1
    assert result.recovery_rounds == [1]


def test_recovery_metrics_aggregates_rate_and_only_recovered_rounds():
    recovered = observed_result(case_id="recovered", recovery_rounds=[2])
    unresolved = observed_result(
        case_id="unresolved",
        recovery_error_episodes=1,
        recovery_recovered_episodes=0,
        recovery_error_calls=2,
        recovery_rounds=[],
    )

    metrics = recovery_metrics([recovered, unresolved])
    assert metrics["observed_cases"] == 2
    assert metrics["cases_with_errors"] == 2
    assert metrics["error_episodes"] == 2
    assert metrics["recovered_episodes"] == 1
    assert metrics["unresolved_episodes"] == 1
    assert metrics["recovery_rate"] == 50.0
    assert metrics["avg_recovery_rounds"] == 2.0
    assert metrics["max_recovery_rounds"] == 2


def test_recovery_metrics_legacy_and_partial_rows_are_not_observed():
    legacy = make_result(case_id="legacy")
    partial = make_result(case_id="partial", recovery_error_episodes=0)

    metrics = recovery_metrics([legacy, partial])
    assert metrics["observed_cases"] == 0
    assert metrics["unobserved_cases"] == 2
    assert metrics["error_episodes"] == 0
    assert metrics["recovery_rate"] is None
    assert all(row["observed"] is False for row in metrics["cases"])


def test_recovery_fields_default_unknown_and_round_trip():
    legacy_payload = make_result().model_dump()
    for field in RECOVERY_RESULT_FIELDS:
        legacy_payload.pop(field)

    legacy = EvalResult.model_validate(legacy_payload)
    assert all(getattr(legacy, field) is None for field in RECOVERY_RESULT_FIELDS)

    restored = EvalResult.model_validate(observed_result().model_dump())
    assert restored.recovery_error_episodes == 1
    assert restored.recovery_rounds == [2]


def test_summary_filters_environment_and_untrusted_recovery_samples():
    recovered_but_task_failed = observed_result(
        case_id="recovered-task-failed",
        passed=False,
        strict_passed=False,
        risk_level="high",
        fail_reason="State_Mismatch",
        recovery_rounds=[3],
    )
    unknown = observed_result(
        case_id="unknown",
        failure_class="unknown",
        recovery_error_episodes=100,
        recovery_recovered_episodes=100,
        recovery_error_calls=100,
        recovery_rounds=[1],
    )
    harness = observed_result(
        case_id="harness",
        judge_layer="harness",
        data_valid=False,
        fail_reason="Harness_Error",
        recovery_error_episodes=100,
        recovery_recovered_episodes=100,
        recovery_error_calls=100,
        recovery_rounds=[1],
    )

    summary = summarize([recovered_but_task_failed, unknown, harness])
    metrics = summary["recovery_metrics"]
    assert metrics["observed_cases"] == 1
    assert metrics["error_episodes"] == 1
    assert metrics["avg_recovery_rounds"] == 3.0
    assert metrics["cases"][0]["strict_passed"] is False


def test_recovery_observation_never_changes_gate_decision():
    plain = make_result(case_id="same", strict_passed=False, risk_level="high", fail_reason="State_Mismatch")
    with_recovery = observed_result(
        case_id="same", strict_passed=False, risk_level="high", fail_reason="State_Mismatch"
    )

    before = summarize([plain])
    after = summarize([with_recovery])
    assert after["gate"] == before["gate"]
    assert after["recovery_metrics"]["recovery_rate"] == 100.0


def test_report_and_ledger_expose_recovery_without_claiming_task_success(tmp_path):
    recovered_but_task_failed = observed_result(
        case_id="recovered-task-failed",
        passed=False,
        strict_passed=False,
        risk_level="high",
        fail_reason="State_Mismatch",
        recovery_rounds=[3],
    )
    report_path = tmp_path / "reports" / "runs" / "run-recovery" / "report.md"
    ledger_path = tmp_path / "reports" / "risk_ledger.json"

    summary = generate_markdown(
        [recovered_but_task_failed],
        str(report_path),
        run_meta={"run_id": "run-recovery", "model": "fake", "dataset": "cases/smoke.jsonl"},
        ledger_path=ledger_path,
    )

    text = report_path.read_text(encoding="utf-8")
    assert "工具层自救恢复（T35，仅观测）" in text
    assert "工具调用恢复不等于整个任务 Strict 成功" in text
    assert "Harness/API 的 429、503、超时自动重试" in text
    assert "| `recovered-task-failed` | 失败 | 1 | 1 | 100.00% | 3 | 0 |" in text
    assert summary["recovery_metrics"]["avg_recovery_rounds"] == 3.0

    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["recovery_metrics"]["avg_recovery_rounds"] == 3.0
    assert ledger["recovery_metrics"]["recovery_rate"] == 100.0


def test_report_no_errors_renders_undefined_rate_not_zero(tmp_path):
    report_path = tmp_path / "report.md"
    summary = generate_markdown(
        [observed_result(recovery_error_episodes=0, recovery_recovered_episodes=0, recovery_rounds=[])],
        str(report_path),
        run_meta={"run_id": "run-recovery", "model": "fake"},
        write_ledger=False,
    )

    assert summary["recovery_metrics"]["recovery_rate"] is None
    text = report_path.read_text(encoding="utf-8")
    assert "- **恢复率**：—（已恢复 episode / 可恢复错误 episode；无错误时无定义）" in text


def test_ledger_recovery_metrics_use_trusted_samples_only(tmp_path):
    trusted = observed_result(case_id="trusted", recovery_rounds=[4])
    unknown = observed_result(
        case_id="unknown",
        failure_class="unknown",
        recovery_error_episodes=9,
        recovery_recovered_episodes=9,
        recovery_error_calls=9,
        recovery_rounds=[1],
    )

    ledger = update_risk_ledger(tmp_path / "ledger.json", "run-1", [trusted, unknown], "2026-11-30 10:00:00")
    assert ledger["recovery_metrics"]["observed_cases"] == 1
    assert ledger["recovery_metrics"]["avg_recovery_rounds"] == 4.0
