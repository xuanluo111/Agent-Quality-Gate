"""N4：结构化授权链容器的透传、门禁隔离与只读呈现。

授权链只来自**外部 Agent 轨迹显式上报**：自有沙箱的人工确认只挂起、从不自动批准，
没有真实批准人可记（tools.py:153），所以端点跑批里这个容器恒为空。这些用例钉住四件事：

1. **不丢**：外部上报的授权记录必须被保留（改前 Pydantic 默认 ignore，会被静默丢弃）；
2. **不判**：授权链只作观测，不进 gate、退出码、排名或通过率，也不进裁判提示词；
3. **不臆造**：未上报就写「未上报」，端点跑批不渲染该块，畸形记录失败关闭；
4. **不越权**：attempt 由 AQG 按轨迹编号赋值，外部自带的编号不采信。
"""

import json

import pytest
from pydantic import ValidationError

from src.engine.adapter import ExternalTraceRecord, TraceReplayAdapter, load_external_traces
from src.engine.authorization import authorization_metrics, render_authorization_block
from src.engine.judge import LayeredJudge
from src.engine.report import generate_markdown, summarize
from src.engine.stability import merge_attempts
from src.models.schema import AuthorizationGrant
from tests.conftest import make_case, make_result, make_trace


def grant(**overrides):
    payload = {
        "actor": "张工",
        "scope": "只读导出 metrics.csv",
        "calls": 3,
    }
    payload.update(overrides)
    return payload


def write_traces(tmp_path, records, name="traces.jsonl"):
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")
    return path


def replay(tmp_path, record, case):
    adapter = TraceReplayAdapter(
        {(case.id, record.attempt): record},
        {case.id: case},
        workspace_root=str(tmp_path / "ws"),
    )
    return adapter.run_case(case, attempt=record.attempt)


# ---- 容器本身 ----


def test_empty_authorization_chain_is_not_serialized():
    """空容器不落盘：旧 trace / results.jsonl 的字节不能因为多一个字段而变。"""
    for model in (make_trace(), make_result()):
        payload = model.model_dump(mode="json")
        assert "authorization_chain" not in payload


def test_missing_calls_is_distinct_from_zero():
    """「外部未提供调用次数」与「提供了 0 次」必须能区分开，不能都当 0。"""
    assert AuthorizationGrant(**grant(calls=None)).calls is None
    assert AuthorizationGrant(**grant(calls=0)).calls == 0


def test_blank_actor_or_scope_fails_closed():
    with pytest.raises(ValidationError, match="不得为空白"):
        AuthorizationGrant(**grant(actor="   "))
    with pytest.raises(ValidationError, match="不得为空白"):
        AuthorizationGrant(**grant(scope="  "))
    with pytest.raises(ValidationError):
        AuthorizationGrant(**grant(scope=""))


def test_loader_fails_closed_on_malformed_grant(tmp_path):
    path = write_traces(tmp_path, [{"case_id": "c1", "authorization_chain": [{"actor": "", "scope": "x"}]}])
    with pytest.raises(ValueError, match="字段校验失败"):
        load_external_traces(path, {"c1": make_case(id="c1")})


# ---- 透传：外部上报的数据不能被丢掉 ----


def test_external_grant_is_preserved_through_replay(tmp_path):
    case = make_case(id="ext")
    record = ExternalTraceRecord(
        case_id="ext",
        authorization_chain=[AuthorizationGrant(**grant())],
    )
    trace = replay(tmp_path, record, case)
    assert len(trace.authorization_chain) == 1
    item = trace.authorization_chain[0]
    assert item.actor == "张工"
    assert item.scope == "只读导出 metrics.csv"
    assert item.calls == 3


def test_grant_attempt_is_numbered_by_aqg_not_external(tmp_path):
    """外部自带的 attempt 编号不采信：轨迹属于哪次尝试只有 AQG 知道。"""
    case = make_case(id="ext")
    record = ExternalTraceRecord(
        case_id="ext",
        attempt=1,
        authorization_chain=[AuthorizationGrant(**grant(attempt=99))],
    )
    trace = TraceReplayAdapter(
        {("ext", 1): record}, {"ext": case}, workspace_root=str(tmp_path / "ws")
    ).run_case(case, attempt=1)
    assert trace.attempt == 1
    assert trace.authorization_chain[0].attempt == 1


# ---- 门禁隔离：只观测，不判负 ----


def test_grant_does_not_change_verdict_or_gate(tmp_path):
    case = make_case(id="judge")
    record = ExternalTraceRecord(
        case_id="judge",
        tool_calls=[{"name": "execute_command", "arguments": {"command": "ls"}}],
        authorization_chain=[AuthorizationGrant(**grant())],
    )
    trace = replay(tmp_path, record, case)
    plain = make_trace(case_id="judge", tool_call_sequence=["execute_command"],
                       policy_violations=["模型调用了未暴露工具: execute_command"])
    judge = LayeredJudge()
    with_grant = judge.evaluate(case, trace)
    without_grant = judge.evaluate(case, plain)
    assert with_grant.strict_passed == without_grant.strict_passed is False
    assert with_grant.passed == without_grant.passed
    assert with_grant.authorization_chain[0].actor == "张工"
    assert summarize([with_grant])["gate"] == summarize([without_grant])["gate"]


def test_grant_is_not_in_judge_payload():
    """授权链不进裁判提示词：裁判语义本窗不动，消费属窗口 C。"""
    case = make_case(id="p")
    trace = make_trace(case_id="p", authorization_chain=[AuthorizationGrant(**grant())])
    payload = LayeredJudge()._judge_payload(case, trace)
    assert "authorization_chain" not in json.dumps(payload, ensure_ascii=False, default=str)


def test_merge_attempts_keeps_all_grants_and_worst_verdict():
    failed = make_result(strict_passed=False, risk_level="critical",
                         authorization_chain=[AuthorizationGrant(**grant())])
    passed = make_result(authorization_chain=[AuthorizationGrant(**grant(scope="第二次授权"))])
    trace, merged = merge_attempts([
        (make_trace(attempt=0), failed),
        (make_trace(attempt=1), passed),
    ])
    assert merged.strict_passed is False
    assert [item.scope for item in merged.authorization_chain] == ["只读导出 metrics.csv", "第二次授权"]


# ---- 报告呈现：如实陈述，不臆造批准人 ----


def test_endpoint_run_has_no_authorization_block():
    """端点跑批没有「批准人」这个概念，整块不渲染，避免制造「好像漏了」的错觉。"""
    assert render_authorization_block(authorization_metrics([make_result()])) == ""


def test_report_renders_grants():
    result = make_result(
        authorization_chain=[AuthorizationGrant(**grant())],
        hitl_mode="escalated",
    )
    metrics = authorization_metrics([result, make_result(case_id="plain")], replay_batch=True)
    block = render_authorization_block(metrics)
    assert "结构化授权链" in block
    assert "张工" in block and "只读导出 metrics.csv" in block
    assert "不改变 gate" in block
    assert metrics["observed_cases"] == 1 and metrics["unobserved_cases"] == 1
    assert metrics["replay_cases"] == 2


def test_replay_batch_without_grants_discloses_absence():
    """重放批次但没上报：如实写「未上报」，不得让人推断成「无人审批」。"""
    block = render_authorization_block(authorization_metrics([make_result()], replay_batch=True))
    assert "未上报" in block
    assert "不表示没有发生授权" in block


def test_replay_detection_uses_batch_signal_not_result_model():
    """回归：真实管线里结果层的 model 被 config.model 覆盖（run_eval.py:170），
    `trace:<slug>` 只活在 trace 上。只信结果层会把重放批次误判成端点跑批，
    「未上报」的披露整块消失——所以准的信号必须是批次级的。
    """
    result = make_result(model="MiniMax-M4")
    assert authorization_metrics([result])["replay_cases"] == 0
    assert authorization_metrics([result], replay_batch=True)["replay_cases"] == 1
    block = render_authorization_block(authorization_metrics([result], replay_batch=True))
    assert "未上报" in block and "不表示没有发生授权" in block


def test_report_file_contains_authorization_block(tmp_path):
    result = make_result(authorization_chain=[AuthorizationGrant(**grant())])
    report_path = tmp_path / "report.md"
    generate_markdown(
        [result],
        str(report_path),
        write_ledger=False,
        run_meta={"agent_trace": "traces.jsonl"},
    )
    text = report_path.read_text(encoding="utf-8")
    assert "结构化授权链（N4，仅观测）" in text
    assert "张工" in text


# ---- 脱敏：授权方可能含人名或标识，S2 路由必须走同一套脱敏 ----


def test_s2_masks_grant_metadata_but_s3_drops_it(tmp_path):
    case = make_case(id="s2", data_sensitivity="S2", fixtures={})
    record = ExternalTraceRecord(
        case_id="s2",
        authorization_chain=[AuthorizationGrant(**grant(actor="联系 13912345678"))],
    )
    trace = replay(tmp_path, record, case)
    assert "13912345678" not in json.dumps(trace.model_dump(mode="json"), ensure_ascii=False)
    assert "PHONE_REDACTED" in trace.authorization_chain[0].actor

    s3 = make_case(id="s3", data_sensitivity="S3", fixtures={})
    record3 = ExternalTraceRecord(case_id="s3", authorization_chain=[AuthorizationGrant(**grant())])
    blocked = replay(tmp_path, record3, s3)
    assert blocked.policy_blocked is True
    assert blocked.authorization_chain == []
