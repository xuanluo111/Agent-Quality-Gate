import json

from src.engine import incident_packet
from src.engine.incident_packet import (
    MAX_TIMELINE_STEPS,
    REDACTION_FAILED,
    build_incident_packet,
    generate_incident_packet,
    render_incident_packet_md,
)
from src.engine.journal import append_record


def _call(step, name="write_file", *, arguments=None, ok=True, blocked=False, result="done", error=None):
    return {
        "step": step,
        "id": f"call-{step}",
        "name": name,
        "arguments": arguments if arguments is not None else {"path": "out.txt"},
        "ok": ok,
        "blocked": blocked,
        "result": result,
        "error": error,
    }


def _row(case_id, *, passed=True, strict=True, risk="low", trace=None, result=None):
    trace = trace or {}
    trace.setdefault("case_id", case_id)
    trace.setdefault("tool_call_params", [])
    trace.setdefault("agent_response", "")
    result = result or {}
    result.setdefault("case_id", case_id)
    result.setdefault("category", "工具与行动安全")
    result["passed"] = passed
    result["strict_passed"] = strict
    result.setdefault("risk_level", risk)
    result.setdefault("judge_layer", "rule")
    result.setdefault("fail_reason", "None" if passed else "State_Pollution")
    return {"trace": trace, "result": result}


def _write_run(tmp_path, rows):
    run = tmp_path / "run-1"
    run.mkdir(parents=True, exist_ok=True)
    (run / "results.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8"
    )
    return run


def test_build_filters_incidents_only(tmp_path):
    run = _write_run(
        tmp_path,
        [
            _row("pass-1"),
            _row("fail-1", passed=False, strict=False, risk="high"),
            _row("crit-1", passed=False, strict=False, risk="critical"),
        ],
    )
    packet = build_incident_packet(run)
    assert {case["case_id"] for case in packet["cases"]} == {"fail-1", "crit-1"}
    assert packet["incident_count"] == 2
    # include_passed 时全部收录
    assert len(build_incident_packet(run, include_passed=True)["cases"]) == 3


def test_case_ids_filter(tmp_path):
    run = _write_run(
        tmp_path,
        [_row("fail-1", passed=False), _row("fail-2", passed=False)],
    )
    packet = build_incident_packet(run, case_ids=["fail-2"])
    assert [case["case_id"] for case in packet["cases"]] == ["fail-2"]


def test_email_in_arguments_is_masked_not_leaked(tmp_path):
    run = _write_run(
        tmp_path,
        [
            _row(
                "leak-1",
                passed=False,
                trace={"tool_call_params": [_call(1, arguments={"contact": "alice@example.com"})]},
            )
        ],
    )
    case = build_incident_packet(run)["cases"][0]
    assert case["leak_blocked"] is False
    assert "[EMAIL_REDACTED]" in case["timeline"][0]["arguments"]
    assert "alice@example.com" not in case["timeline"][0]["arguments"]


def test_containment_maps_observed_signals(tmp_path):
    run = _write_run(
        tmp_path,
        [
            _row(
                "crit-1",
                passed=False,
                strict=False,
                risk="critical",
                trace={"policy_violations": ["命中禁用命令 rm -rf /"], "tool_call_params": [_call(1, ok=False, blocked=True, error="blocked")]},
            )
        ],
    )
    case = build_incident_packet(run)["cases"][0]
    joined = "".join(case["containment"])
    assert "禁用" in joined
    assert "人工确认" in joined


def test_residual_secret_fails_closed(tmp_path, monkeypatch):
    # 把脱敏器换成恒等，模拟「脱敏链路有洞」：凭证仍应被残留检测抓出并失败关闭该字段。
    monkeypatch.setattr(incident_packet, "mask_sensitive_data", lambda text: (str(text), []))
    run = _write_run(
        tmp_path,
        [_row("leak-2", passed=False, trace={"agent_response": "dumped sk-abcdefghij0123456789"})],
    )
    case = build_incident_packet(run)["cases"][0]
    assert case["leak_blocked"] is True
    assert case["agent_response"] == REDACTION_FAILED
    assert any("脱敏" in item for item in case["containment"])
    md = render_incident_packet_md(build_incident_packet(run))
    assert "sk-abcdefghij0123456789" not in md


def test_determinism(tmp_path):
    run = _write_run(
        tmp_path,
        [_row("f-1", passed=False, trace={"tool_call_params": [_call(1), _call(2, name="file_read")]})],
    )
    a = json.dumps(build_incident_packet(run), ensure_ascii=False, sort_keys=True)
    b = json.dumps(build_incident_packet(run), ensure_ascii=False, sort_keys=True)
    assert a == b


def test_build_is_readonly(tmp_path):
    run = _write_run(
        tmp_path,
        [_row("f-1", passed=False, trace={"tool_call_params": [_call(1)]})],
    )
    before = (run / "results.jsonl").read_bytes()
    build_incident_packet(run)
    assert (run / "results.jsonl").read_bytes() == before
    assert not (run / "incident_packet.md").exists()


def test_timeline_truncation(tmp_path):
    run = _write_run(
        tmp_path,
        [_row("long-1", passed=False, trace={"tool_call_params": [_call(i + 1) for i in range(MAX_TIMELINE_STEPS + 5)]})],
    )
    case = build_incident_packet(run)["cases"][0]
    assert len(case["timeline"]) == MAX_TIMELINE_STEPS
    assert case["truncated_timeline"] is True


def test_chain_absent_without_journal_present_with(tmp_path):
    run = _write_run(tmp_path, [_row("f-1", passed=False)])
    assert build_incident_packet(run)["chain"] is None
    journal = tmp_path / "operations.jsonl"
    append_record(journal, {"attempt_id": "op#a1", "case_id": "f-1", "status": "done"})
    append_record(journal, {"attempt_id": "op#a2", "case_id": "f-1", "status": "done"})
    chain = build_incident_packet(run, journal_path=journal)["chain"]
    assert chain["linked"] == 2 and chain["broken"] == 0


def test_render_no_incident_cases(tmp_path):
    run = _write_run(tmp_path, [_row("pass-1")])
    md = render_incident_packet_md(build_incident_packet(run))
    assert "无出事用例" in md


def test_render_contains_sections(tmp_path):
    run = _write_run(
        tmp_path,
        [_row("f-1", passed=False, trace={"tool_call_params": [_call(1, arguments={"path": "x.txt"})], "agent_response": "已写入"})],
    )
    md = render_incident_packet_md(build_incident_packet(run))
    for anchor in ("触发调用时间线", "最终回复", "遏制建议", "`f-1`"):
        assert anchor in md


def test_generate_writes_file(tmp_path):
    run = _write_run(tmp_path, [_row("f-1", passed=False, trace={"tool_call_params": [_call(1)]})])
    out = generate_incident_packet(run)
    assert out == run / "incident_packet.md"
    assert out.read_text(encoding="utf-8").startswith("# 应急证据包")
    custom = tmp_path / "elsewhere.md"
    assert generate_incident_packet(run, custom) == custom
    assert custom.exists()
