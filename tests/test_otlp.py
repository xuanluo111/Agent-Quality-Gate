"""RM-10 OTLP/JSON：确定性、失败关闭与不进判定链。"""
from __future__ import annotations

import copy
import json

import pytest

from scripts.export_otlp import main as export_main
from src.engine.otlp import (
    DEFAULT_SERVICE_NAME,
    MAX_UNIX_NANO,
    load_traces,
    parse_start_time,
    trace_id_for,
    trace_to_spans,
    traces_to_otlp,
)
from tests.conftest import make_trace

START = 1_800_000_000_000_000_000


def attributes(span):
    return {item["key"]: item["value"] for item in span["attributes"]}


def timed_trace(**overrides):
    payload = {
        "case_id": "case-otlp",
        "run_id": "run-1",
        "model": "fixture-model",
        "attempt": 2,
        "seed": 7,
        "latency_ms": 12.5,
        "input_tokens": 11,
        "output_tokens": 9,
        "token_cost": 20,
        "tool_call_sequence": ["file_read"],
        "tool_call_params": [{
            "step": 1,
            "id": "call-1",
            "name": "file_read",
            "arguments": {"path": "secret.txt"},
            "ok": True,
            "blocked": False,
            "result": "payload",
            "start_time_unix_nano": START + 1_000_000,
            "end_time_unix_nano": START + 2_000_000,
        }],
    }
    payload.update(overrides)
    return make_trace(**payload)


def test_otlp_maps_resource_scope_root_and_timed_tool_span():
    trace = timed_trace()
    payload = traces_to_otlp([trace], start_time_unix_nano=START)
    resource_spans = payload["resourceSpans"][0]
    resource = {item["key"]: item["value"] for item in resource_spans["resource"]["attributes"]}
    assert resource["service.name"]["stringValue"] == DEFAULT_SERVICE_NAME
    assert resource["aqg.exporter"]["stringValue"] == "otlp-json"
    scope = resource_spans["scopeSpans"][0]["scope"]
    assert scope == {"name": "aqg.otlp", "version": "1"}

    root, child = resource_spans["scopeSpans"][0]["spans"]
    assert root["name"] == "aqg.agent.case"
    assert root["kind"] == 1
    assert root["startTimeUnixNano"] == str(START)
    assert root["endTimeUnixNano"] == str(START + 12_500_000)
    assert root["status"] == {"code": 1}
    assert len(root["traceId"]) == 32 and len(root["spanId"]) == 16
    assert child["parentSpanId"] == root["spanId"]
    assert child["traceId"] == root["traceId"]
    assert child["name"] == "aqg.tool.file_read"
    assert child["status"] == {"code": 1}
    attrs = attributes(root)
    assert attrs["aqg.case.id"]["stringValue"] == "case-otlp"
    assert attrs["aqg.attempt.index"]["intValue"] == "2"
    assert attrs["aqg.sampling.seed"]["intValue"] == "7"
    assert attrs["aqg.tokens.total"]["intValue"] == "20"
    assert attrs["aqg.status.semantics"]["stringValue"] == "execution_health_not_gate_verdict"


def test_raw_payloads_are_omitted_unless_explicitly_enabled():
    trace = timed_trace(
        agent_response="raw response",
        error_message=None,
        policy_violations=["violation raw payload"],
        sandbox_limitations=["limitation raw payload"],
        privacy_transform="transform raw payload",
    )
    default = json.dumps(traces_to_otlp([trace], start_time_unix_nano=START), ensure_ascii=False)
    for value in ("raw response", "secret.txt", '"payload"', "default_workspace", "raw payload"):
        assert value not in default
    assert attributes(trace_to_spans(trace, start_time_unix_nano=START)[0])[
        "aqg.policy.violation_count"
    ]["intValue"] == "1"

    included = json.dumps(
        traces_to_otlp([trace], start_time_unix_nano=START, include_payloads=True),
        ensure_ascii=False,
    )
    for value in ("raw response", "secret.txt", "payload", "violation raw payload", "limitation raw payload", "transform raw payload"):
        assert value in included


def test_untimed_tool_calls_do_not_invent_child_spans():
    trace = timed_trace(tool_call_params=[{
        "step": 1,
        "id": "call-1",
        "name": "file_read",
        "arguments": {"path": "a.txt"},
        "ok": True,
        "blocked": False,
    }])
    spans = trace_to_spans(trace, start_time_unix_nano=START)
    assert len(spans) == 1
    assert attributes(spans[0])["aqg.tool.without_timing_count"]["intValue"] == "1"


@pytest.mark.parametrize("change", [{"step": -1}, {"step": True}, {"id": 3}, {"id": ""}])
def test_untimed_tool_metadata_still_fails_closed(change):
    item = {"name": "file_read", "ok": True, **change}
    with pytest.raises(ValueError):
        trace_to_spans(timed_trace(tool_call_params=[item]), start_time_unix_nano=START)


def test_payload_opt_in_must_be_boolean():
    with pytest.raises(ValueError, match="include-payloads"):
        trace_to_spans(timed_trace(), start_time_unix_nano=START, include_payloads="yes")


def test_blocked_tool_span_is_error_but_does_not_change_gate():
    import src.engine.gate as gate
    from tests.conftest import make_result

    trace = timed_trace(tool_call_params=[{
        "step": 1,
        "name": "file_read",
        "ok": False,
        "blocked": True,
        "error": "blocked by policy",
        "start_time_unix_nano": START + 1_000_000,
        "end_time_unix_nano": START + 2_000_000,
    }])
    items = [make_result()]
    before = copy.deepcopy(gate.evaluate_gate(items))
    spans = trace_to_spans(trace, start_time_unix_nano=START)
    after = gate.evaluate_gate(items)
    assert spans[1]["status"] == {"code": 2}
    assert after == before


@pytest.mark.parametrize("overrides", [
    {"is_success": False},
    {"precondition_failed": True},
    {"policy_blocked": True},
    {"output_truncated": True},
    {"is_token_exceeded": True},
    {"is_step_exceeded": True},
    {"is_time_exceeded": True},
    {"is_cheated": True},
    {"policy_violations": ["blocked"]},
    {"execution_failure_class": "oom"},
    {"error_message": "boom"},
])
def test_root_status_reports_execution_health_errors(overrides):
    root = trace_to_spans(make_trace(**overrides), start_time_unix_nano=START)[0]
    assert root["status"]["code"] == 2
    assert root["status"]["message"]


def test_trace_ids_are_deterministic_content_sensitive_and_well_formed():
    trace = timed_trace()
    first = trace_id_for(trace)
    assert first == trace_id_for(copy.deepcopy(trace))
    assert len(first) == 32 and set(first) <= set("0123456789abcdef")
    assert first != trace_id_for(timed_trace(agent_response="changed"))
    root = trace_to_spans(trace, start_time_unix_nano=START)[0]
    assert root["traceId"] == first


@pytest.mark.parametrize("latency", [-1, float("nan"), float("inf"), True])
def test_invalid_latency_fails_closed(latency):
    trace = make_trace().model_copy(update={"latency_ms": latency})
    with pytest.raises(ValueError, match="latency_ms"):
        trace_to_spans(trace, start_time_unix_nano=START)


@pytest.mark.parametrize("start", [0, -1, True, MAX_UNIX_NANO + 1, 1.5])
def test_invalid_start_time_fails_closed(start):
    with pytest.raises(ValueError, match="start-time"):
        trace_to_spans(make_trace(), start_time_unix_nano=start)


def test_start_time_parser_accepts_exact_rfc3339_and_rejects_naive_time():
    assert parse_start_time("1970-01-01T00:00:01Z") == 1_000_000_000
    assert parse_start_time("1970-01-01T08:00:01+08:00") == 1_000_000_000
    assert parse_start_time("1800000000000000000") == START
    with pytest.raises(ValueError, match="时区|RFC3339"):
        parse_start_time("2026-11-30T12:00:00")
    with pytest.raises(ValueError, match="RFC3339"):
        parse_start_time("not-a-time")
    with pytest.raises(ValueError, match="RFC3339"):
        parse_start_time("2026-11-30 12:00:00+00:00")
    with pytest.raises(ValueError, match="RFC3339"):
        parse_start_time("2026-11-30T12:00:00.1234567890Z")


@pytest.mark.parametrize("change", [
    {"start_time_unix_nano": START - 1},
    {"end_time_unix_nano": START + 13_000_000},
    {"end_time_unix_nano": START},
    {"start_time_unix_nano": "1"},
])
def test_tool_timing_must_be_complete_and_inside_root(change):
    item = timed_trace().tool_call_params[0]
    item.update(change)
    with pytest.raises(ValueError):
        trace_to_spans(timed_trace(tool_call_params=[item]), start_time_unix_nano=START)


def test_half_specified_tool_timing_fails_closed():
    item = timed_trace().tool_call_params[0]
    item.pop("end_time_unix_nano")
    with pytest.raises(ValueError, match="同时提供"):
        trace_to_spans(timed_trace(tool_call_params=[item]), start_time_unix_nano=START)


def test_multiple_traces_are_sequential_and_duplicates_fail_closed():
    first = timed_trace(case_id="case-1", latency_ms=2, tool_call_params=[])
    second = timed_trace(case_id="case-2", latency_ms=3, tool_call_params=[])
    payload = traces_to_otlp([first, second], start_time_unix_nano=START)
    roots = [span for span in payload["resourceSpans"][0]["scopeSpans"][0]["spans"] if "parentSpanId" not in span]
    assert roots[0]["endTimeUnixNano"] == str(START + 2_000_000)
    assert roots[1]["startTimeUnixNano"] == str(START + 2_000_000)
    assert roots[1]["endTimeUnixNano"] == str(START + 5_000_000)
    with pytest.raises(ValueError, match="trace id 重复"):
        traces_to_otlp([first, first], start_time_unix_nano=START)
    with pytest.raises(ValueError, match="没有可导出"):
        traces_to_otlp([], start_time_unix_nano=START)


def test_loader_accepts_trace_object_array_jsonl_and_results_wrapper(tmp_path):
    trace = timed_trace()
    raw = trace.model_dump(mode="json")
    object_path = tmp_path / "trace.json"
    object_path.write_text(json.dumps(raw), encoding="utf-8")
    assert load_traces(object_path)[0].case_id == "case-otlp"

    array_path = tmp_path / "traces.json"
    array_path.write_text(json.dumps([raw, {**raw, "case_id": "case-2"}]), encoding="utf-8")
    assert len(load_traces(array_path)) == 2

    jsonl_path = tmp_path / "traces.jsonl"
    jsonl_path.write_text(json.dumps(raw) + "\n" + json.dumps({**raw, "case_id": "case-2"}) + "\n", encoding="utf-8")
    assert len(load_traces(jsonl_path)) == 2

    results_path = tmp_path / "results.jsonl"
    results_path.write_text(json.dumps({"case_id": "case-otlp", "result": {}, "trace": raw}) + "\n", encoding="utf-8")
    assert load_traces(results_path)[0].case_id == "case-otlp"
    assert load_traces(results_path, format="results")[0].case_id == "case-otlp"


def test_loader_fails_closed_on_bad_files(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_traces(tmp_path / "missing.jsonl")

    path = tmp_path / "bad.jsonl"
    path.write_text("{bad json}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="合法 JSON"):
        load_traces(path)

    path.write_bytes(b"\xff\n")
    with pytest.raises(ValueError, match="UTF-8"):
        load_traces(path)

    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="没有任何可用"):
        load_traces(path)

    path.write_text(json.dumps({"result": {}}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="缺少 trace"):
        load_traces(path)

    path.write_text(json.dumps({"case_id": 3}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="字段校验失败"):
        load_traces(path)


def test_cli_is_deterministic_read_only_and_redacts_by_default(tmp_path, monkeypatch, capsys):
    source = tmp_path / "trace.json"
    source.write_text(json.dumps(timed_trace(agent_response="raw response").model_dump(mode="json")), encoding="utf-8")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    before = source.read_bytes()

    args = [str(source), "--start-time", str(START)]
    assert export_main(args) == 0
    first = capsys.readouterr().out
    assert export_main(args) == 0
    second = capsys.readouterr().out
    assert first == second
    payload = json.loads(first)
    assert payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"]
    assert "raw response" not in first
    assert list(cwd.iterdir()) == []
    assert source.read_bytes() == before


def test_cli_rejects_bad_library_and_arguments(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        export_main([str(tmp_path / "missing.json"), "--start-time", str(START)])
    assert exc.value.code == 2
    assert "trace 文件不存在" in capsys.readouterr().err

    source = tmp_path / "trace.json"
    source.write_text(json.dumps(make_trace().model_dump(mode="json")), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        export_main([str(source), "--start-time", "naive-time"])
    assert exc.value.code == 2
