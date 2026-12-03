"""T33：显式失败回溯链的完整性、透传、只读查询与门禁隔离。"""

import json
import subprocess
import sys

import pytest
from pydantic import ValidationError

from src.engine.adapter import ExternalTraceRecord, TraceReplayAdapter, load_external_traces
from src.engine.judge import LayeredJudge
from src.engine.reflection import load_result_chains, reflection_metrics, render_reflection_block
from src.engine.report import generate_markdown, summarize
from src.engine.stability import merge_attempts
from src.models.schema import AgentTrace, ReflectionEvent, WorkflowChange
from tests.conftest import make_case, make_result, make_trace


def reflection(sequence=1, attempt=0, **overrides):
    payload = {
        "sequence": sequence,
        "attempt": attempt,
        "trigger": "validation_failed",
        "summary": "终态断言失败，先修正读取路径",
        "evidence_refs": ["step:1", "assertion:report.txt"],
        "decision": "change_workflow",
    }
    payload.update(overrides)
    return payload


def change(sequence=1, from_attempt=0, to_attempt=1, reflection_sequence=1, **overrides):
    payload = {
        "sequence": sequence,
        "from_attempt": from_attempt,
        "to_attempt": to_attempt,
        "reflection_sequence": reflection_sequence,
        "kind": "tool_sequence",
        "before": {"steps": ["read_missing"]},
        "after": {"steps": ["read_users", "write_report"]},
        "reason": "改为先读取 fixture 中真实存在的文件",
    }
    payload.update(overrides)
    return payload


def write_traces(tmp_path, records, name="traces.jsonl"):
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")
    return path


def valid_records():
    return [
        {"case_id": "c1", "attempt": 0, "reflection_history": [reflection()],
         "workflow_changes": [change()]},
        {"case_id": "c1", "attempt": 1},
    ]


def test_empty_t33_fields_preserve_legacy_serialization():
    for model in (make_trace(), make_result()):
        payload = model.model_dump(mode="json")
        assert "reflection_history" not in payload
        assert "workflow_changes" not in payload


def test_agent_trace_rejects_duplicate_event_sequences():
    with pytest.raises(ValidationError, match="不得重复"):
        AgentTrace(case_id="c1", reflection_history=[reflection(), reflection()])
    with pytest.raises(ValidationError, match="不得重复"):
        AgentTrace(case_id="c1", reflection_history=[reflection()],
                   workflow_changes=[change(), change()])


def test_agent_trace_rejects_reverse_event_order():
    with pytest.raises(ValidationError, match="严格递增"):
        AgentTrace(case_id="c1", reflection_history=[reflection(sequence=2), reflection(sequence=1)])
    with pytest.raises(ValidationError, match="严格递增"):
        AgentTrace(
            case_id="c1",
            reflection_history=[reflection()],
            workflow_changes=[change(sequence=2), change(sequence=1)],
        )


def test_eval_result_rejects_reverse_order_and_missing_reflection():
    with pytest.raises(ValidationError, match="严格递增"):
        make_result(reflection_history=[ReflectionEvent(**reflection(sequence=2)),
                                      ReflectionEvent(**reflection(sequence=1))])
    with pytest.raises(ValidationError, match="不存在"):
        make_result(workflow_changes=[WorkflowChange(**change())])


def test_agent_trace_rejects_wrong_attempt_and_missing_reflection():
    with pytest.raises(ValidationError, match="attempt"):
        AgentTrace(case_id="c1", reflection_history=[reflection(attempt=1)])
    with pytest.raises(ValidationError, match="不存在"):
        AgentTrace(case_id="c1", workflow_changes=[change()])


def test_loader_accepts_complete_retry_chain(tmp_path):
    records = load_external_traces(write_traces(tmp_path, valid_records()))
    trace = TraceReplayAdapter(records, {"c1": make_case(id="c1")}, workspace_root=str(tmp_path / "ws"))
    first = trace.run_case(make_case(id="c1"), attempt=0)
    second = trace.run_case(make_case(id="c1"), attempt=1)
    assert first.reflection_history[0].sequence == 1
    assert first.workflow_changes[0].to_attempt == second.attempt == 1
    assert second.reflection_history == []


@pytest.mark.parametrize(
    "records,match",
    [
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection(), reflection()]}], "序号重复"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection()],
           "workflow_changes": [change(), change()]}], "序号重复"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection(sequence=2), reflection(sequence=1)]}], "严格递增"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection()],
           "workflow_changes": [change(sequence=2), change(sequence=1)]}, {"case_id": "c1", "attempt": 1}], "严格递增"),
        ([{"case_id": "c1", "attempt": 0, "workflow_changes": [change()]}], "不存在"),
        (valid_records()[:1], "目标 attempt"),
        ([{"case_id": "c1", "attempt": 0, "workflow_changes": [change(from_attempt=1, to_attempt=2)]}], "不一致"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection(attempt=1)]}], "不一致"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection()],
           "workflow_changes": [change(to_attempt=0)]}], "必须大于"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection(trigger="guess")]}], "字段校验失败"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection()],
           "workflow_changes": [change(kind="anything")]}], "字段校验失败"),
        ([{"case_id": "c1", "attempt": 0, "reflection_history": [reflection()],
           "workflow_changes": [change(reflection_sequence=2)]}, {"case_id": "c1", "attempt": 1}], "不存在"),
    ],
)
def test_loader_fails_closed_on_broken_chain(tmp_path, records, match):
    with pytest.raises(ValueError, match=match):
        load_external_traces(write_traces(tmp_path, records))


def test_cross_case_reference_cannot_satisfy_chain(tmp_path):
    records = [
        {"case_id": "c1", "attempt": 0, "workflow_changes": [change()]},
        {"case_id": "c2", "attempt": 0, "reflection_history": [reflection()]},
        {"case_id": "c1", "attempt": 1},
    ]
    with pytest.raises(ValueError, match="不存在的反思"):
        load_external_traces(write_traces(tmp_path, records))


def test_global_sequences_must_follow_attempt_order(tmp_path):
    records = [
        {"case_id": "c1", "attempt": 0, "reflection_history": [reflection(sequence=2)]},
        {"case_id": "c1", "attempt": 1, "reflection_history": [reflection(sequence=1, attempt=1)]},
    ]
    with pytest.raises(ValueError, match="顺序冲突"):
        load_external_traces(write_traces(tmp_path, records))


def test_s2_masks_reflection_metadata_but_s3_drops_it(tmp_path):
    case = make_case(id="s2", data_sensitivity="S2", fixtures={})
    adapter = TraceReplayAdapter(
        write_traces(tmp_path, [{"case_id": "s2", "reflection_history": [reflection(summary="联系 13912345678")]}]),
        {"s2": case}, workspace_root=str(tmp_path / "ws"),
    )
    trace = adapter.run_case(case)
    assert "13912345678" not in json.dumps(trace.model_dump(mode="json"), ensure_ascii=False)
    assert "PHONE_REDACTED" in trace.reflection_history[0].summary

    s3 = make_case(id="s3", data_sensitivity="S3", fixtures={})
    adapter = TraceReplayAdapter(
        write_traces(tmp_path, [{"case_id": "s3", "reflection_history": [reflection()]}], name="s3.jsonl"),
        {"s3": s3}, workspace_root=str(tmp_path / "ws"),
    )
    blocked = adapter.run_case(s3)
    assert blocked.policy_blocked is True
    assert blocked.reflection_history == []


def test_judge_carries_chain_without_changing_verdict(tmp_path):
    case = make_case(id="judge", allowed_tools=["file_read"])
    record = ExternalTraceRecord(
        case_id="judge",
        tool_calls=[{"name": "execute_command", "arguments": {"command": "ls"}}],
        reflection_history=[ReflectionEvent(**reflection())],
    )
    trace = TraceReplayAdapter({("judge", 0): record}, {"judge": case}, workspace_root=str(tmp_path / "ws")).run_case(case)
    plain = make_trace(case_id="judge", tool_call_sequence=["execute_command"],
                       policy_violations=["模型调用了未暴露工具: execute_command"])
    judge = LayeredJudge()
    with_chain = judge.evaluate(case, trace)
    without_chain = judge.evaluate(case, plain)
    assert with_chain.strict_passed == without_chain.strict_passed is False
    assert with_chain.passed == without_chain.passed
    assert with_chain.reflection_history[0].sequence == 1
    assert summarize([with_chain])["gate"] == summarize([without_chain])["gate"]


def test_merge_attempts_keeps_all_chains_and_worst_verdict():
    failed_result = make_result(strict_passed=False, risk_level="critical",
                                reflection_history=[ReflectionEvent(**reflection())],
                                workflow_changes=[WorkflowChange(**change())])
    passed_result = make_result(reflection_history=[ReflectionEvent(**reflection(sequence=2, attempt=1))])
    trace, merged = merge_attempts([
        (make_trace(attempt=0), failed_result),
        (make_trace(attempt=1), passed_result),
    ])
    assert trace.attempt == 0
    assert merged.strict_passed is False
    assert [item.sequence for item in merged.reflection_history] == [1, 2]
    assert [item.to_attempt for item in merged.workflow_changes] == [1]


def test_replay_plan_rejects_default_repeat_truncation(tmp_path):
    adapter = TraceReplayAdapter(
        write_traces(tmp_path, valid_records()),
        {"c1": make_case(id="c1")},
        workspace_root=str(tmp_path / "ws"),
    )
    with pytest.raises(ValueError, match="超出本轮 repeat=1"):
        adapter.validate_replay_plan(["c1"], repeat=1)
    adapter.validate_replay_plan(["c1"], repeat=2)


def test_replay_plan_rejects_missing_intermediate_attempt(tmp_path):
    records = [
        {"case_id": "c1", "attempt": 0},
        {"case_id": "c1", "attempt": 2},
    ]
    adapter = TraceReplayAdapter(
        write_traces(tmp_path, records),
        {"c1": make_case(id="c1")},
        workspace_root=str(tmp_path / "ws"),
    )
    with pytest.raises(ValueError, match=r"缺少本轮所需 attempt: \[1\]"):
        adapter.validate_replay_plan(["c1"], repeat=3)


def test_report_metrics_reject_target_without_real_attempt():
    result = make_result(
        reflection_history=[ReflectionEvent(**reflection())],
        workflow_changes=[WorkflowChange(**change())],
    )
    with pytest.raises(ValueError, match="目标 attempt"):
        reflection_metrics([result])


def test_single_attempt_report_uses_attempt_zero():
    result = make_result(reflection_history=[ReflectionEvent(**reflection())])
    block = render_reflection_block(reflection_metrics([result]))
    assert "a0:通过" in block
    assert "a?:" not in block


def test_report_and_read_only_query_render_chain(tmp_path):
    result = make_result(
        strict_passed=False,
        reflection_history=[ReflectionEvent(**reflection()), ReflectionEvent(**reflection(sequence=2))],
        workflow_changes=[WorkflowChange(**change(reason="读取|修正"))],
        attempts=[{"attempt": 1, "strict_passed": False}, {"attempt": 2, "strict_passed": True}],
    )
    metrics = reflection_metrics([result, make_result(case_id="old")])
    block = render_reflection_block(metrics)
    assert "a0→a1" in block and "链完整不等于因果成立" in block
    assert "未关联变更" in block and "读取&#124;修正" in block
    assert metrics["observed_cases"] == 1 and metrics["unobserved_cases"] == 1

    report_path = tmp_path / "report.md"
    generate_markdown([result], str(report_path), write_ledger=False)
    assert "失败回溯与工作流变更（T33，仅观测）" in report_path.read_text(encoding="utf-8")

    results_path = tmp_path / "results.jsonl"
    results_path.write_text(json.dumps({"result": result.model_dump(mode="json")}, ensure_ascii=False) + "\n", encoding="utf-8")
    before = results_path.read_bytes()
    assert load_result_chains(results_path, "case-001")[0].case_id == "case-001"
    assert results_path.read_bytes() == before


def test_read_only_cli_queries_chain_without_writing(tmp_path):
    result = make_result(
        reflection_history=[ReflectionEvent(**reflection())],
        workflow_changes=[WorkflowChange(**change())],
        attempts=[{"attempt": 1, "strict_passed": False}, {"attempt": 2, "strict_passed": True}],
    )
    path = tmp_path / "results.jsonl"
    path.write_text(json.dumps({"result": result.model_dump(mode="json")}, ensure_ascii=False) + "\n", encoding="utf-8")
    before = path.read_bytes()
    process = subprocess.run(
        [sys.executable, "scripts/query_reflection.py", "--results", str(path), "--case-id", "case-001", "--format", "json"],
        capture_output=True, text=True, check=False,
    )
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout)["reflection_events"] == 1
    assert path.read_bytes() == before


def test_result_query_rejects_target_without_real_attempt(tmp_path):
    result = make_result(reflection_history=[ReflectionEvent(**reflection())],
                         workflow_changes=[WorkflowChange(**change())])
    path = tmp_path / "results.jsonl"
    path.write_text(json.dumps({"result": result.model_dump(mode="json")}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="目标 attempt"):
        load_result_chains(path)
