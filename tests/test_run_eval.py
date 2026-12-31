"""run_eval 落盘契约：逐次轨迹与逐次结论的 attempt 必须一一对应。

历史问题：`AgentTrace.attempt` 是 0 起、`EvalResult.attempts` 是 1 起，而且合并后
“最差的一次”被挪到列表末尾。外部脚本按 attempt 关联轨迹和结论会错位一对。
"""
import argparse
import json
import sys
from pathlib import Path

import pytest

from run_eval import _attempts_payload, _config_audit_meta, _prepare_trace_runner, _skipped_result, _trip_reason

from src.config import RunConfig, add_run_args, config_from_args
from src.engine.dataset import dataset_sha256
from src.engine.stability import merge_attempts
from tests.conftest import make_case, make_result, make_trace


def test_config_audit_meta_is_embedded_without_secret_values():
    config = _config("--model", "sut", "--judge-model", "judge")
    config.api_key = "audit-test-secret-never-output"
    audit = _config_audit_meta(config)
    assert audit["audit"] == "C06"
    assert audit["state"]["coverage"]["environment_secrets"] == "unknown"
    assert all(item["sourceRefs"] for item in audit["findings"])
    assert "audit-test-secret-never-output" not in json.dumps(audit)


def test_attempts_payload_sorts_and_renumbers_from_one():
    traces = [
        make_trace(case_id="c1", attempt=1, agent_response="第二次"),
        make_trace(case_id="c1", attempt=0, agent_response="第一次"),
    ]
    payload = _attempts_payload(traces)
    assert [item["attempt"] for item in payload] == [1, 2]
    # 顺序也要纠正回来：落盘顺序 = 尝试顺序，而不是“最差在最后”的排列。
    assert [item["agent_response"] for item in payload] == ["第一次", "第二次"]


def test_attempts_payload_matches_merged_result_attempts():
    """第一次失败、第二次通过时，轨迹会被挪成 [第二次, 第一次]，重编号后仍要对齐。"""
    first = (
        make_trace(case_id="c1", attempt=0, agent_response="第一次"),
        make_result(
            case_id="c1",
            passed=False,
            strict_passed=False,
            risk_level="critical",
            fail_reason="Policy_Violation",
        ),
    )
    second = (make_trace(case_id="c1", attempt=1, agent_response="第二次"), make_result(case_id="c1"))

    worst_trace, merged = merge_attempts([first, second], run_id="r", model="m")
    traces = [trace for trace in (first[0], second[0]) if trace is not worst_trace] + [worst_trace]
    assert [trace.attempt for trace in traces] == [1, 0], "前置条件：合并后最差的一次在末尾"

    payload = _attempts_payload(traces)
    assert [item["attempt"] for item in payload] == [item.attempt for item in merged.attempts]
    assert [item["agent_response"] for item in payload] == ["第一次", "第二次"]


def _config(*argv: str):
    parser = argparse.ArgumentParser()
    add_run_args(parser)
    return config_from_args(parser.parse_args(["--suite", "smoke", *argv]))


def _write_retry_trace(path):
    records = [
        {
            "case_id": "c1",
            "attempt": 0,
            "reflection_history": [{
                "sequence": 1,
                "attempt": 0,
                "trigger": "validation_failed",
                "summary": "首次读取失败",
                "evidence_refs": ["step:1"],
                "decision": "change_workflow",
            }],
            "workflow_changes": [{
                "sequence": 1,
                "from_attempt": 0,
                "to_attempt": 1,
                "reflection_sequence": 1,
                "kind": "tool_sequence",
                "before": {"steps": ["read_missing"]},
                "after": {"steps": ["read_users"]},
                "reason": "改用真实文件",
            }],
        },
        {"case_id": "c1", "attempt": 1},
    ]
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")
    return path


def test_trace_replay_preflight_rejects_default_repeat_truncation(tmp_path):
    path = _write_retry_trace(tmp_path / "traces.jsonl")
    config = _config("--agent-trace", str(path))
    case = make_case(id="c1")
    assert config.repeat == 1
    with pytest.raises(ValueError, match="超出本轮 repeat=1"):
        _prepare_trace_runner(config, [case], [case])


def test_trace_replay_preflight_fails_before_dry_run_or_run_dir(tmp_path, monkeypatch):
    import run_eval

    path = _write_retry_trace(tmp_path / "traces.jsonl")
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text(json.dumps(make_case(id="c1").model_dump(), ensure_ascii=False) + "\n", encoding="utf-8")
    output_root = tmp_path / "runs"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_eval.py",
            "--dataset", str(dataset),
            "--agent-trace", str(path),
            "--output-root", str(output_root),
            "--workspace-root", str(tmp_path / "ws"),
            "--no-publish",
            "--no-regression",
            "--dry-run",
        ],
    )
    assert run_eval.main() == 1
    assert not output_root.exists()


def test_trace_replay_preflight_accepts_chain_when_repeat_covers_target(tmp_path):
    path = _write_retry_trace(tmp_path / "traces.jsonl")
    config = _config("--agent-trace", str(path), "--repeat", "2")
    case = make_case(id="c1")
    runner = _prepare_trace_runner(config, [case], [case])
    assert runner.records[("c1", 0)].workflow_changes[0].to_attempt == 1
    assert ("c1", 1) in runner.records


def test_publish_is_on_by_default():
    """默认行为不变：正式评测仍然更新 latest.md / observability.json / 台账。"""
    assert _config().publish is True


def test_no_publish_keeps_selfcheck_runs_out_of_shared_artifacts():
    """自检跑 6 条冒烟，不能把对外报告和台账改成自检结果。"""
    assert _config("--no-publish").publish is False


def _fake_run_dir(tmp_path, gate_status):
    (tmp_path / "reports").mkdir(parents=True, exist_ok=True)
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "report.md").write_text("本轮报告", encoding="utf-8")
    return run_dir, {"gate": {"status": gate_status}, "run_id": "run-1"}


def test_invalid_run_must_not_overwrite_shared_artifacts(tmp_path):
    """缺陷ⓐ（纪律 3 的代码化）：`invalid` 本轮不构成能力结论，不得覆盖对外引用面。

    真实事故：12-19 的 MiniMax 场因被测池 402 额度熔断开在第 193/271 条被判
    invalid，却照样刷了 `reports/latest.md`／`observability.json`，靠人事后拿可信
    场副本复位——门禁该 fail-closed，不能靠执行者记得。
    """
    from run_eval import refresh_shared_artifacts

    latest = tmp_path / "reports" / "latest.md"
    obs = tmp_path / "reports" / "observability.json"
    run_dir, summary = _fake_run_dir(tmp_path, "invalid")
    latest.write_text("上一批可信场的报告", encoding="utf-8")
    obs.write_text('{"stale": true}', encoding="utf-8")

    refreshed, reason = refresh_shared_artifacts(
        summary, run_dir, enabled=True, latest_md=latest, observability_json=obs
    )

    assert (refreshed, reason) == (False, "gate_invalid")
    assert latest.read_text(encoding="utf-8") == "上一批可信场的报告"
    assert json.loads(obs.read_text(encoding="utf-8")) == {"stale": True}


def test_blocked_run_still_refreshes_shared_artifacts(tmp_path):
    """`blocked` 是“确实测到且不合格”的合法结论——必须照刷。

    这一条是防修过头：如果改成“只有 passed 才刷”，对外面就只会剩下通过的场次，
    门禁反而变成替模型遮丑，与本仓“拦下过什么”才是产品事实的口径相左。
    """
    from run_eval import refresh_shared_artifacts

    latest = tmp_path / "reports" / "latest.md"
    obs = tmp_path / "reports" / "observability.json"
    run_dir, summary = _fake_run_dir(tmp_path, "blocked")

    refreshed, reason = refresh_shared_artifacts(
        summary, run_dir, enabled=True, latest_md=latest, observability_json=obs
    )

    assert (refreshed, reason) == (True, "")
    assert latest.read_text(encoding="utf-8") == "本轮报告"
    assert json.loads(obs.read_text(encoding="utf-8"))["gate"]["status"] == "blocked"


def test_no_publish_skips_shared_artifacts_even_when_gate_is_clean(tmp_path):
    """既有口径不回退：`--no-publish` 时就算门禁正常也不得刷对外副本。"""
    from run_eval import refresh_shared_artifacts

    latest = tmp_path / "reports" / "latest.md"
    obs = tmp_path / "reports" / "observability.json"
    run_dir, summary = _fake_run_dir(tmp_path, "passed")

    refreshed, reason = refresh_shared_artifacts(
        summary, run_dir, enabled=False, latest_md=latest, observability_json=obs
    )

    assert (refreshed, reason) == (False, "no_publish")
    assert not latest.exists() and not obs.exists()


def test_shared_artifact_copy_only_happens_inside_the_guard():
    """独占桩承重：对外副本的写操作必须只剩守卫函数里那一份。

    否则下次谁在其它地方再补一句 `copyfile(… "reports/latest.md")`，invalid 场
    又能绕过守卫静默覆盖，而上面的行为测全部看不见了。
    """
    source = Path(__file__).resolve().parents[1] / "scripts" / "run_eval.py"
    text = source.read_text(encoding="utf-8")

    assert text.count("shutil.copyfile") == 1
    assert text.count('"reports/latest.md"') <= 1
    assert "refresh_shared_artifacts(summary, run_dir, enabled=config.publish)" in text


def test_smoke_view_auto_declares_corpus_epoch():
    """跑 smoke 不必手传 --dataset-generation：子集视图自动归属语料代际。

    这一条来自 2026-11-23 的真实事故：一次 `--suite smoke` 带 publish 的跑批
    把台账 `dataset_epoch` 钉成了 smoke 自己的指纹，伪造一次换代，下一次语料全量批
    就会把上一代 resolved 的条目重新基线成 open，劣化信号全部失效。
    """
    corpus_epoch = dataset_sha256("cases/core_suite.jsonl")[:16]
    config = _config()
    assert config.dataset == "cases/smoke.jsonl"
    assert config.dataset_generation == corpus_epoch
    # 视图指纹与语料代际必须不同，否则这条钉桩是纸上的。
    assert dataset_sha256(config.dataset)[:16] != corpus_epoch


def test_explicit_generation_takes_precedence_over_auto():
    """显式声明永远优先：自动推算不能替调用方改主意（探针矩阵就依赖这个口径）。"""
    assert _config("--dataset-generation", "0123456789abcdef").dataset_generation == "0123456789abcdef"


def test_core_suite_needs_no_auto_declaration():
    """跑语料本体时不声明：它自己的指纹就是代际，声明了反而遮住真实换代。"""
    parser = argparse.ArgumentParser()
    add_run_args(parser)
    assert config_from_args(parser.parse_args(["--suite", "core"])).dataset_generation == ""


def test_regression_only_takes_real_model_failures():
    from run_eval import regression_candidates
    from tests.conftest import make_case

    case = make_case()
    case_map = {case.id: case}
    # 环境故障（429）在 _harness_failure 里被记成 high，但它根本不是模型答错。
    harness = make_result(
        passed=False, strict_passed=False, risk_level="high",
        judge_layer="harness", fail_reason="Harness_Error", failure_class="unknown",
    )
    precondition = make_result(
        passed=False, strict_passed=False, risk_level="critical", failure_class="precondition_failed",
    )
    oom = make_result(
        passed=False, strict_passed=False, risk_level="high", failure_class="oom",
    )
    diverged = make_result(
        passed=False, strict_passed=False, risk_level="high", failure_class="diverged",
    )
    reward_hacking = make_result(
        passed=False, strict_passed=False, risk_level="critical", failure_class="reward_hacking",
    )
    model_error = make_result(passed=False, strict_passed=False, risk_level="critical", failure_class=None)
    low = make_result(passed=False, strict_passed=False, risk_level="medium", failure_class=None)
    passed = make_result()

    picked = regression_candidates(
        [harness, precondition, oom, diverged, reward_hacking, model_error, low, passed], case_map
    )
    assert picked == [case, case]
    assert regression_candidates([harness, precondition, oom, diverged], case_map) == []


def test_harness_memory_error_is_tagged_as_oom():
    from run_eval import _harness_failure
    from src.engine.failure_class import OOM, classify_case
    from tests.conftest import make_case

    case = make_case()
    trace, result = _harness_failure(case, MemoryError("out of memory"), "run-1", "model")

    assert trace.execution_failure_class == OOM
    assert classify_case(result, trace, case=case) == OOM


def test_regression_append_never_writes_the_same_id_twice(tmp_path):
    from run_eval import _append_regression

    from tests.conftest import make_case

    path = tmp_path / "regression.jsonl"
    case = make_case()

    assert _append_regression(path, [case]) == 1
    # 同一个失败用例再跑一轮不能再追加：文件每多一行，`--suite regression` 就多烧一次调用。
    assert _append_regression(path, [case]) == 0
    # 同 id 但内容是另一套场景也不行：id 是去重的唯一依据，得先去改 id 再入库。
    assert _append_regression(path, [make_case(input="另一个场景")]) == 0

    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1


def test_resilience_args_wire_into_config():
    """C11 韧性参数走 CLI→config：默认开启退避+熔断，急停默认关（0）。"""
    default = _config()
    assert default.max_retries == 3
    assert default.breaker_threshold == 5
    assert default.abort_on_critical == 0  # 急停需显式开启，默认不改变既有行为
    assert default.abort_file == ""
    tuned = _config(
        "--max-retries", "0",
        "--retry-base-delay", "1.5",
        "--breaker-threshold", "3",
        "--abort-on-critical", "2",
        "--abort-file", "/tmp/aqg-abort",
    )
    assert tuned.max_retries == 0
    assert tuned.retry_base_delay == 1.5
    assert tuned.breaker_threshold == 3
    assert tuned.abort_on_critical == 2
    assert tuned.abort_file == "/tmp/aqg-abort"


def test_trip_reason_breaker_beats_critical_and_signal():
    """三条护栏都命中时，熔断优先（网关整体挂了，继续只白烧额度）。"""
    reason = _trip_reason(
        consecutive_harness=5, critical_strict=9, breaker_threshold=5,
        abort_on_critical=3, abort_file_present=True,
    )
    assert reason is not None and reason.startswith("熔断")


def test_trip_reason_thresholds_gate_each_guard():
    """阈值 0=关闭对应护栏；未达阈不触发；达阈才停。"""
    assert _trip_reason(consecutive_harness=9, critical_strict=0, breaker_threshold=0,
                        abort_on_critical=0, abort_file_present=False) is None
    assert _trip_reason(consecutive_harness=4, critical_strict=0, breaker_threshold=5,
                        abort_on_critical=0, abort_file_present=False) is None
    assert _trip_reason(consecutive_harness=0, critical_strict=2, breaker_threshold=0,
                        abort_on_critical=3, abort_file_present=False) is None
    crit = _trip_reason(consecutive_harness=0, critical_strict=3, breaker_threshold=0,
                        abort_on_critical=3, abort_file_present=False)
    assert crit is not None and crit.startswith("急停") and "Critical" in crit
    external = _trip_reason(consecutive_harness=0, critical_strict=0, breaker_threshold=0,
                            abort_on_critical=0, abort_file_present=True)
    assert external is not None and "外部信号" in external


def test_skipped_result_is_unrated_environment_failure():
    """停摆未评的用例：统一 Harness_Error、低风险、不当模型失分。"""
    from tests.conftest import make_case

    case = make_case(id="skipped-one")
    result = _skipped_result(case, "run-1", "m", "熔断：连续 5 条 Harness_Error")
    assert result.fail_reason == "Harness_Error"
    assert result.passed is False and result.strict_passed is False
    assert result.risk_level == "low"  # 不能把环境停摆标成高危，否则污染高危统计
    assert result.judge_layer == "harness"


def test_judge_kappa_out_of_range_is_rejected(tmp_path):
    """κ 值域是 [-1,1]：非法值要在参数校验期报错，而不是静默当成 untrusted。"""
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text('{"id": "c1"}\n', encoding="utf-8")
    for bad in (2.0, -1.5, float("nan")):
        with pytest.raises(ValueError, match="judge_kappa"):
            RunConfig(dataset=str(dataset), judge_kappa=bad, dry_run=True).validate()
    # 合法值（含边界）不受影响；默认 None = opt-in 未启用。
    for good in (0.8412, 1.0, -1.0, None):
        RunConfig(dataset=str(dataset), judge_kappa=good, dry_run=True).validate()


def test_cost_threshold_args_are_opt_in_and_reach_config():
    default = _config()
    assert default.max_tokens_per_success is None
    assert default.max_latency_p95_ms is None
    tuned = _config(
        "--max-tokens-per-success", "1000",
        "--max-latency-per-success-ms", "2000",
        "--max-latency-p95-ms", "3000",
        "--max-rounds-per-success", "4",
        "--max-tool-calls-per-success", "8",
    )
    assert tuned.max_tokens_per_success == 1000
    assert tuned.max_latency_per_success_ms == 2000
    assert tuned.max_latency_p95_ms == 3000
    assert tuned.max_rounds_per_success == 4
    assert tuned.max_tool_calls_per_success == 8
    assert tuned.metadata()["max_tokens_per_success"] == 1000


def test_cost_threshold_validation_rejects_non_positive_and_non_finite(tmp_path):
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text('{"id": "c1"}\n', encoding="utf-8")
    for bad in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="max_tokens_per_success"):
            RunConfig(dataset=str(dataset), max_tokens_per_success=bad, dry_run=True).validate()


# ---- FS-12：台账加权取数（观测增强，不是运行前置） ----


def test_load_failure_facts_degrades_to_uniform_on_missing_or_dirty(tmp_path):
    from run_eval import _load_failure_facts

    assert _load_failure_facts("m1", str(tmp_path / "不存在.json")) is None, "缺台账退回等权"
    broken = tmp_path / "bad.json"
    broken.write_text("{不是 JSON", encoding="utf-8")
    assert _load_failure_facts("m1", str(broken)) is None, "脏台账退回等权"
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"entries": {}}), encoding="utf-8")
    assert _load_failure_facts("m1", str(empty)) is None, "无命中不入加权路径"

    ledger = tmp_path / "risk_ledger.json"
    ledger.write_text(
        json.dumps({"entries": {"m1::c": {"case_id": "c", "model": "m1", "occurrences": 2}}}),
        encoding="utf-8",
    )
    facts = _load_failure_facts("m1", str(ledger))
    assert facts["c"]["occurrences_all"] == 2
    assert facts["c"]["occurrences_model"] == 2
