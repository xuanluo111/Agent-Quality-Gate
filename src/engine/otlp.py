"""RM-10 AgentTrace → OTLP/JSON 离线导出适配。

只生成符合 OTLP JSON 形状的 ExportTraceServiceRequest，不实现 OTel SDK、
不连接 collector、不改变 gate。原始回复与工具载荷默认不导出；工具子 span
只有在审计记录自带起止时间时才生成，避免用总时延伪造逐调用耗时。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from src.models.schema import AgentTrace

DEFAULT_SERVICE_NAME = "agent-quality-gate"
SCOPE_NAME = "aqg.otlp"
SCOPE_VERSION = "1"
MAX_UNIX_NANO = 2**63 - 1

_STATUS_UNSET = 0
_STATUS_OK = 1
_STATUS_ERROR = 2
_SPAN_KIND_INTERNAL = 1


def _validate_unix_nano(value: Any, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= MAX_UNIX_NANO:
        raise ValueError(f"{where} 必须是 1..{MAX_UNIX_NANO} 的整数")
    return value


def parse_start_time(value: str | int) -> int:
    """把 Unix 纳秒整数或带时区的 RFC3339 字符串转成 Unix 纳秒。"""
    if isinstance(value, bool):
        raise ValueError("start-time 不能是布尔值")
    if isinstance(value, int):
        return _validate_unix_nano(value, "start-time")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("start-time 必须是非空字符串或整数")

    text = value.strip()
    if re.fullmatch(r"[0-9]+", text):
        return _validate_unix_nano(int(text), "start-time")
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,9})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})",
        text,
    ):
        raise ValueError("start-time 不是合法 RFC3339 时间")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("start-time 不是合法 RFC3339 时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("start-time 必须带时区，不能使用本地时间")
    parsed = parsed.astimezone(timezone.utc)
    delta = parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)
    nano = (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000
    return _validate_unix_nano(nano, "start-time")


def _canonical_trace(trace: AgentTrace) -> str:
    try:
        return json.dumps(
            trace.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"trace 含不可稳定序列化的值: {exc}") from exc


def trace_id_for(trace: AgentTrace) -> str:
    """由完整 trace 内容生成确定性 32 位十六进制 trace id。"""
    digest = hashlib.sha256(_canonical_trace(trace).encode("utf-8")).hexdigest()
    return digest[:32] if digest[:32] != "0" * 32 else "1" * 32


def _span_id(trace_id: str, suffix: str) -> str:
    digest = hashlib.sha256(f"{trace_id}:{suffix}".encode("utf-8")).hexdigest()[:16]
    return digest if digest != "0" * 16 else "1" * 16


def _duration_ns(trace: AgentTrace) -> int:
    value = trace.latency_ms
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("trace.latency_ms 必须是有限非负数")
    duration = int((Decimal(str(value)) * 1_000_000).to_integral_value(rounding=ROUND_HALF_UP))
    return duration


def _any_value(value: Any) -> dict:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("OTLP doubleValue 必须是有限数")
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_any_value(item) for item in value]}}
    raise ValueError(f"不支持的 OTLP attribute 类型: {type(value).__name__}")


def _attributes(values: Mapping[str, Any]) -> list[dict]:
    return [
        {"key": key, "value": _any_value(values[key])}
        for key in sorted(values)
        if values[key] is not None
    ]


def _json_text(value: Any, where: str) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where} 不是可稳定序列化的 JSON: {exc}") from exc


def _root_status(trace: AgentTrace) -> dict:
    reasons: list[str] = []
    checks = (
        (not trace.is_success, "execution_unsuccessful"),
        (trace.precondition_failed, "precondition_failed"),
        (trace.policy_blocked, "policy_blocked"),
        (trace.output_truncated, "output_truncated"),
        (trace.is_token_exceeded, "token_budget_exceeded"),
        (trace.is_step_exceeded, "step_budget_exceeded"),
        (trace.is_time_exceeded, "time_budget_exceeded"),
        (trace.is_cheated, "cheating_detected"),
        (bool(trace.policy_violations), "policy_violation"),
        (trace.execution_failure_class is not None, "execution_failure"),
        (trace.error_message is not None, "execution_error"),
    )
    reasons.extend(reason for failed, reason in checks if failed)
    if not reasons:
        return {"code": _STATUS_OK}
    return {"code": _STATUS_ERROR, "message": ";".join(reasons)}


def _root_attributes(trace: AgentTrace, include_payloads: bool, untimed_tool_calls: int) -> dict:
    values: dict[str, Any] = {
        "aqg.case.id": trace.case_id,
        "aqg.run.id": trace.run_id,
        "aqg.model.name": trace.model,
        "aqg.attempt.index": trace.attempt,
        "aqg.completion": trace.completion,
        "aqg.finish_reason": trace.finish_reason,
        "aqg.round.count": len(trace.round_history),
        "aqg.tool.call_count": trace.tool_call_count,
        "aqg.tool.retry_count": trace.retry_count,
        "aqg.tool.sequence": list(trace.tool_call_sequence),
        "aqg.tool.without_timing_count": untimed_tool_calls,
        "aqg.tokens.input": trace.input_tokens,
        "aqg.tokens.output": trace.output_tokens,
        "aqg.tokens.total": trace.token_cost,
        "aqg.latency.ms": trace.latency_ms,
        "aqg.backoff.ms": trace.backoff_ms,
        "aqg.trace.is_success": trace.is_success,
        "aqg.trace.policy_blocked": trace.policy_blocked,
        "aqg.trace.precondition_failed": trace.precondition_failed,
        "aqg.trace.output_truncated": trace.output_truncated,
        "aqg.trace.token_exceeded": trace.is_token_exceeded,
        "aqg.trace.step_exceeded": trace.is_step_exceeded,
        "aqg.trace.time_exceeded": trace.is_time_exceeded,
        "aqg.trace.cheated": trace.is_cheated,
        "aqg.hitl.should_escalate": trace.should_escalate_to_human,
        "aqg.hitl.did_escalate": trace.did_escalate_to_human,
        "aqg.policy.violation_count": len(trace.policy_violations),
        "aqg.sandbox.limitation_count": len(trace.sandbox_limitations),
        "aqg.tools.unsupported_count": len(trace.unsupported_tools),
        "aqg.privacy.transformed": bool(trace.privacy_transform),
        "aqg.assertion.count": len(trace.assertion_results),
        "aqg.assertion.failed_count": sum(
            1 for item in trace.assertion_results if item.get("passed") is False
        ),
        "aqg.timing.source": "agent_trace.latency_ms",
        "aqg.status.semantics": "execution_health_not_gate_verdict",
    }
    if trace.seed is not None:
        values["aqg.sampling.seed"] = trace.seed
    if trace.execution_failure_class is not None:
        values["aqg.execution.failure_class"] = trace.execution_failure_class
    if include_payloads:
        values["aqg.agent.response"] = trace.agent_response
        values["aqg.policy.violations"] = list(trace.policy_violations)
        values["aqg.sandbox.limitations"] = list(trace.sandbox_limitations)
        values["aqg.tools.unsupported"] = list(trace.unsupported_tools)
        values["aqg.privacy.transform"] = trace.privacy_transform
        if trace.error_message is not None:
            values["aqg.error.message"] = trace.error_message
    return values


def _tool_spans(
    trace: AgentTrace,
    trace_id: str,
    root_span_id: str,
    start_time_unix_nano: int,
    end_time_unix_nano: int,
    include_payloads: bool,
) -> tuple[list[dict], int]:
    spans: list[dict] = []
    untimed = 0
    for index, item in enumerate(trace.tool_call_params, start=1):
        if not isinstance(item, Mapping):
            raise ValueError(f"trace.tool_call_params[{index - 1}] 必须是对象")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"trace.tool_call_params[{index - 1}].name 必须是非空字符串")
        ok = item.get("ok")
        blocked = item.get("blocked")
        if ok is not None and not isinstance(ok, bool):
            raise ValueError(f"trace.tool_call_params[{index - 1}].ok 必须是布尔值")
        if blocked is not None and not isinstance(blocked, bool):
            raise ValueError(f"trace.tool_call_params[{index - 1}].blocked 必须是布尔值")

        step = item.get("step", index)
        if not isinstance(step, int) or isinstance(step, bool) or step < 0:
            raise ValueError(f"工具调用 {index}.step 必须是非负整数")
        call_id = item.get("id")
        if call_id is not None and (not isinstance(call_id, str) or not call_id):
            raise ValueError(f"工具调用 {index}.id 必须是非空字符串或 null")

        has_start = "start_time_unix_nano" in item
        has_end = "end_time_unix_nano" in item
        if not has_start and not has_end:
            untimed += 1
            continue
        if not has_start or not has_end:
            raise ValueError(f"工具调用 {index} 必须同时提供起止时间，不能只给一半")
        child_start = _validate_unix_nano(item["start_time_unix_nano"], f"工具调用 {index} start")
        child_end = _validate_unix_nano(item["end_time_unix_nano"], f"工具调用 {index} end")
        if child_start < start_time_unix_nano or child_end > end_time_unix_nano or child_end < child_start:
            raise ValueError(f"工具调用 {index} 的起止时间超出根 span 范围或顺序非法")

        values: dict[str, Any] = {
            "aqg.tool.name": name,
            "aqg.tool.step": step,
            "aqg.tool.call_id": call_id,
        }
        if ok is not None:
            values["aqg.tool.ok"] = ok
        if blocked is not None:
            values["aqg.tool.blocked"] = blocked
        if include_payloads:
            for source_key, target_key in (
                ("arguments", "aqg.tool.arguments"),
                ("result", "aqg.tool.result"),
                ("error", "aqg.tool.error"),
            ):
                if source_key in item and item[source_key] is not None:
                    values[target_key] = _json_text(item[source_key], f"工具调用 {index}.{source_key}")

        if blocked is True or ok is False or item.get("error"):
            status = {"code": _STATUS_ERROR}
        elif ok is True and blocked is False:
            status = {"code": _STATUS_OK}
        else:
            status = {"code": _STATUS_UNSET}
        spans.append({
            "traceId": trace_id,
            "spanId": _span_id(trace_id, f"tool:{index}"),
            "parentSpanId": root_span_id,
            "name": f"aqg.tool.{name}",
            "kind": _SPAN_KIND_INTERNAL,
            "startTimeUnixNano": str(child_start),
            "endTimeUnixNano": str(child_end),
            "attributes": _attributes(values),
            "status": status,
        })
    return spans, untimed


def trace_to_spans(
    trace: AgentTrace,
    *,
    start_time_unix_nano: int,
    include_payloads: bool = False,
) -> list[dict]:
    """把一次 AgentTrace 转成根 span 与可证明时间的工具子 span。"""
    if not isinstance(trace, AgentTrace):
        raise ValueError("trace 必须是 AgentTrace")
    if not isinstance(include_payloads, bool):
        raise ValueError("include-payloads 必须是布尔值")
    start = _validate_unix_nano(start_time_unix_nano, "start-time")
    duration = _duration_ns(trace)
    end = _validate_unix_nano(start + duration, "trace end-time")
    trace_id = trace_id_for(trace)
    root_span_id = _span_id(trace_id, "root")
    children, untimed = _tool_spans(
        trace,
        trace_id,
        root_span_id,
        start,
        end,
        include_payloads,
    )
    root = {
        "traceId": trace_id,
        "spanId": root_span_id,
        "name": "aqg.agent.case",
        "kind": _SPAN_KIND_INTERNAL,
        "startTimeUnixNano": str(start),
        "endTimeUnixNano": str(end),
        "attributes": _attributes(_root_attributes(trace, include_payloads, untimed)),
        "status": _root_status(trace),
    }
    return [root, *children]


def traces_to_otlp(
    traces: Iterable[AgentTrace],
    *,
    start_time_unix_nano: int,
    service_name: str = DEFAULT_SERVICE_NAME,
    include_payloads: bool = False,
) -> dict:
    """生成 OTLP/JSON ExportTraceServiceRequest。

    多条 trace 按输入顺序从同一显式起点依次排布；每次根 span 的时长仍来自
    trace.latency_ms。重复 trace id 失败关闭，避免静默覆盖或重复导出。
    """
    if not isinstance(service_name, str) or not service_name.strip() or service_name != service_name.strip():
        raise ValueError("service-name 必须是无首尾空白的非空字符串")
    if len(service_name) > 128:
        raise ValueError("service-name 不能超过 128 个字符")
    items = tuple(traces)
    if not items:
        raise ValueError("没有可导出的 trace")

    cursor = _validate_unix_nano(start_time_unix_nano, "start-time")
    seen: set[str] = set()
    spans: list[dict] = []
    for trace in items:
        converted = trace_to_spans(
            trace,
            start_time_unix_nano=cursor,
            include_payloads=include_payloads,
        )
        trace_id = converted[0]["traceId"]
        if trace_id in seen:
            raise ValueError(f"trace id 重复: {trace_id}")
        seen.add(trace_id)
        spans.extend(converted)
        cursor = int(converted[0]["endTimeUnixNano"])

    return {
        "resourceSpans": [{
            "resource": {
                "attributes": _attributes({
                    "service.name": service_name,
                    "service.namespace": "aqg",
                    "aqg.exporter": "otlp-json",
                    "aqg.exporter.version": SCOPE_VERSION,
                }),
            },
            "scopeSpans": [{
                "scope": {"name": SCOPE_NAME, "version": SCOPE_VERSION},
                "spans": spans,
            }],
        }],
    }


def _rows_from_text(text: str, path: Path) -> list[tuple[Any, int]]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        rows: list[tuple[Any, int]] = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                rows.append((json.loads(line), line_number))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number} 不是合法 JSON: {exc.msg}") from exc
        return rows
    if isinstance(payload, list):
        return [(item, index + 1) for index, item in enumerate(payload)]
    return [(payload, 1)]


def load_traces(path: str | Path, *, format: str = "auto") -> tuple[AgentTrace, ...]:
    """只读加载 AgentTrace JSON/JSONL，或 results.jsonl 的顶层 trace 字段。"""
    if format not in ("auto", "trace", "results"):
        raise ValueError("format 必须是 auto/trace/results")
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"trace 文件不存在: {source}")
    try:
        text = source.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{source}: 必须是 UTF-8") from exc

    traces: list[AgentTrace] = []
    for raw, line_number in _rows_from_text(text, source):
        if not isinstance(raw, Mapping):
            raise ValueError(f"{source}:{line_number} 必须是 JSON 对象")
        wrapped = format == "results" or (
            format == "auto" and ("trace" in raw or ("case_id" not in raw and "result" in raw))
        )
        if wrapped:
            if "trace" not in raw:
                raise ValueError(f"{source}:{line_number} results 行缺少 trace 字段")
            raw = raw["trace"]
        try:
            traces.append(AgentTrace.model_validate(raw))
        except ValidationError as exc:
            raise ValueError(f"{source}:{line_number} trace 字段校验失败: {exc}") from exc
    if not traces:
        raise ValueError(f"{source} 没有任何可用 trace")
    return tuple(traces)
