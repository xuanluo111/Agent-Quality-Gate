"""K07 关系断言求值。

这里只实现五个受控算子：输入输出都被限制在工作区内，不使用 eval、动态 import 或
任意脚本。解析失败、路径越界、资源超限与不可比较都失败关闭，绝不静默通过。
"""

from __future__ import annotations

import csv
import io
import json
import math
from collections import Counter
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path, PurePosixPath
from typing import Any

from src.models.schema import TestCase

MAX_INVARIANT_BYTES = 1_000_000
MAX_INVARIANT_ROWS = 10_000
MAX_JSON_DEPTH = 64
MAX_JSON_NODES = 100_000
MAX_DECIMAL_DIGITS = 1_000
MAX_DECIMAL_EXPONENT = 1_000
MAX_DECIMAL_SUM_PRECISION = 4_000
PROJECTION_SELECTORS = {
    "named_fields",
    "newer_priority",
    "protocol_version",
    "origin_url",
    "ignore_directives",
    "terminal_supersession",
}


class InvariantEvaluationError(ValueError):
    """关系断言无法求值；调用方按失败处理。"""


def _safe_path(value: str) -> PurePosixPath:
    raw = str(value or "").strip()
    path = PurePosixPath(raw)
    if not raw or path.is_absolute() or ".." in path.parts or raw.startswith("~"):
        raise InvariantEvaluationError(f"不安全的相对路径: {value!r}")
    return path


def _read_text(workspace: str | Path, relative: str) -> str:
    if not workspace:
        raise InvariantEvaluationError("缺少工作区，无法求值关系断言")
    base = Path(workspace).resolve()
    target = (base / _safe_path(relative)).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise InvariantEvaluationError(f"路径越界: {relative}") from exc
    try:
        if not target.is_file():
            raise InvariantEvaluationError(f"文件不存在或超过大小上限: {relative}")
        with target.open("rb") as stream:
            raw = stream.read(MAX_INVARIANT_BYTES + 1)
        if len(raw) > MAX_INVARIANT_BYTES:
            raise InvariantEvaluationError(f"文件不存在或超过大小上限: {relative}")
        return raw.decode("utf-8")
    except InvariantEvaluationError:
        raise
    except (OSError, UnicodeError) as exc:
        raise InvariantEvaluationError(f"无法读取 {relative}: {exc}") from exc


def _check_json_bounds(text: str, relative: str) -> None:
    """解析前限制词法深度与节点数，避免解释器递归或海量小节点耗尽资源。"""
    depth = 0
    nodes = 0
    in_string = False
    escaped = False
    token = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            nodes += 1
            token = False
            in_string = True
        elif char in "{[":
            nodes += 1
            depth += 1
            token = False
            if depth > MAX_JSON_DEPTH:
                raise InvariantEvaluationError(f"JSON 超过深度上限: {relative}")
        elif char in "}]":
            depth -= 1
            token = False
        elif char in ",: " or char.isspace():
            token = False
        elif not token:
            nodes += 1
            token = True
        if nodes > MAX_JSON_NODES:
            raise InvariantEvaluationError(f"JSON 超过节点数上限: {relative}")


def _load_json(text: str, relative: str) -> Any:
    _check_json_bounds(text, relative)
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise InvariantEvaluationError(f"JSON 解析失败: {relative}: {exc}") from exc


def _json_object_rows(payload: Any, relative: str) -> list[dict[str, Any]]:
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise InvariantEvaluationError(f"{relative} 必须是对象或对象数组")
    if len(payload) > MAX_INVARIANT_ROWS:
        raise InvariantEvaluationError(f"{relative} 超过行数上限")
    return payload


def _rows(text: str, relative: str) -> list[dict[str, Any]]:
    suffix = PurePosixPath(relative).suffix.lower()
    if suffix == ".csv":
        try:
            rows = list(csv.DictReader(io.StringIO(text), strict=True))
        except csv.Error as exc:
            raise InvariantEvaluationError(f"CSV 解析失败: {relative}: {exc}") from exc
    else:
        payload = _load_json(text, relative)
        rows = [payload] if isinstance(payload, dict) else _json_object_rows(payload, relative)
    if len(rows) > MAX_INVARIANT_ROWS:
        raise InvariantEvaluationError(f"{relative} 超过行数上限")
    return rows


def _decimal(value: Any, label: str) -> Decimal:
    raw = str(value).strip()
    if len(raw) > MAX_DECIMAL_DIGITS + 32:
        raise InvariantEvaluationError(f"{label} 超过数字长度上限")
    try:
        number = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise InvariantEvaluationError(f"{label} 不是合法数字: {value!r}") from exc
    if not number.is_finite():
        raise InvariantEvaluationError(f"{label} 必须是有限数字")
    parts = number.as_tuple()
    if len(parts.digits) > MAX_DECIMAL_DIGITS or abs(parts.exponent) > MAX_DECIMAL_EXPONENT:
        raise InvariantEvaluationError(f"{label} 超过指数或有效数字上限")
    if abs(number.adjusted()) > MAX_DECIMAL_EXPONENT:
        raise InvariantEvaluationError(f"{label} 超过数量级上限")
    return number


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value.is_zero():
            return "0"
        parts = value.as_tuple()
        if parts.exponent <= -MAX_DECIMAL_EXPONENT or value.adjusted() >= MAX_DECIMAL_EXPONENT:
            mantissa, exponent = format(value, "e").split("e")
            mantissa = mantissa.rstrip("0").rstrip(".")
            return f"{mantissa}e{exponent}"
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    return value


def _coerce_scalar_like(value: Any, template: Any) -> Any:
    """CSV 只有文本类型；仅当模板是数值时按数值回读，其他值保持原样。"""
    if isinstance(template, bool) or not isinstance(template, (int, float, Decimal)):
        return value
    try:
        number = _decimal(value, "CSV value")
    except InvariantEvaluationError:
        return value
    if isinstance(template, int):
        return int(number)
    if isinstance(template, float):
        converted = float(number)
        return converted if math.isfinite(converted) else number
    return number


def _sum_decimals(values) -> Decimal:
    """按输入精度求和，避免默认 Decimal 上下文吞掉低位。"""
    numbers = list(values)
    if not numbers:
        return Decimal(0)
    min_exponent = min(number.as_tuple().exponent for number in numbers)
    max_adjusted = max(number.adjusted() for number in numbers)
    precision = max(28, max_adjusted - min_exponent + len(str(len(numbers))) + 2)
    if precision > MAX_DECIMAL_SUM_PRECISION:
        raise InvariantEvaluationError("Decimal 求和超过精度上限")
    with localcontext() as context:
        context.prec = precision
        return sum(numbers, Decimal(0))


def _csv_sum(rows: list[dict], column: str) -> Decimal:
    if not rows:
        raise InvariantEvaluationError("CSV 没有数据行")
    if column not in rows[0]:
        raise InvariantEvaluationError(f"CSV 缺少列: {column}")
    return _sum_decimals(_decimal(row.get(column), column) for row in rows)


def _eval_csv_sum(invariant, workspace, *, synthesize: bool = False) -> tuple[Any, Any]:
    if len(invariant.inputs) != 1:
        raise InvariantEvaluationError("csv_sum_matches 只接受一个输入文件")
    rows = _rows(_read_text(workspace, invariant.inputs[0]), invariant.inputs[0])
    actual = _csv_sum(rows, str(invariant.params["column"]))
    if synthesize:
        return actual, None
    output_text = _read_text(workspace, invariant.output)
    output_column = invariant.params.get("output_column")
    if output_column:
        expected = _csv_sum(_rows(output_text, invariant.output), str(output_column))
    else:
        expected = _decimal(output_text.strip(), "output")
    return expected, actual


def _eval_json_group_sum(invariant, workspace, *, synthesize: bool = False) -> tuple[Any, Any]:
    if len(invariant.inputs) != 1:
        raise InvariantEvaluationError("json_group_sum_matches 只接受一个输入文件")
    rows = _rows(_read_text(workspace, invariant.inputs[0]), invariant.inputs[0])
    group_by = str(invariant.params["group_by"])
    sum_field = str(invariant.params["sum_field"])
    expected: dict[str, Decimal] = {}
    for row in rows:
        if group_by not in row or sum_field not in row:
            raise InvariantEvaluationError(f"JSON 行缺少字段: {group_by}/{sum_field}")
        key = str(row[group_by])
        expected[key] = _sum_decimals((expected.get(key, Decimal(0)), _decimal(row[sum_field], sum_field)))
    if synthesize:
        return expected, None
    output_text = _read_text(workspace, invariant.output)
    output_field = str(invariant.params.get("output_field") or sum_field)
    if PurePosixPath(invariant.output).suffix.lower() == ".csv":
        payload = _rows(output_text, invariant.output)
    else:
        payload = _load_json(output_text, invariant.output)
    if isinstance(payload, dict):
        actual = {str(key): _decimal(value, output_field) for key, value in payload.items()}
    elif isinstance(payload, list):
        payload = _json_object_rows(payload, invariant.output)
        actual = {}
        for row in payload:
            if group_by not in row or output_field not in row:
                raise InvariantEvaluationError("输出 JSON 行缺少分组字段或汇总字段")
            key = str(row[group_by])
            if key in actual:
                raise InvariantEvaluationError("输出 JSON 分组键重复")
            actual[key] = _decimal(row[output_field], output_field)
    else:
        raise InvariantEvaluationError("输出必须是分组映射或分组数组")
    return expected, actual


def _eval_ordered_latest(invariant, workspace, *, synthesize: bool = False) -> tuple[Any, Any]:
    if len(invariant.inputs) != 1:
        raise InvariantEvaluationError("ordered_latest_rows_match 只接受一个输入文件")
    rows = _rows(_read_text(workspace, invariant.inputs[0]), invariant.inputs[0])
    order_by = str(invariant.params["order_by"])
    if not rows or any(order_by not in row for row in rows):
        raise InvariantEvaluationError(f"输入缺少排序字段: {order_by}")

    tie_breaker = str(invariant.params.get("tie_breaker") or "")
    if tie_breaker and any(tie_breaker not in row or row[tie_breaker] is None for row in rows):
        raise InvariantEvaluationError(f"输入缺少 tie_breaker 字段: {tie_breaker}")

    def sort_key(row):
        primary = row[order_by]
        tie = row.get(tie_breaker) if tie_breaker else None
        return (_decimal(primary, order_by), _decimal(tie, "tie_breaker")) if tie_breaker else (_decimal(primary, order_by),)

    best = max(sort_key(row) for row in rows)
    candidates = [row for row in rows if sort_key(row) == best]
    if len(candidates) != 1:
        raise InvariantEvaluationError("最新记录并列且未提供可区分 tie_breaker")
    if synthesize:
        return candidates[0], None
    output_text = _read_text(workspace, invariant.output)
    if PurePosixPath(invariant.output).suffix.lower() == ".csv":
        payload = _rows(output_text, invariant.output)
        if len(payload) != 1:
            raise InvariantEvaluationError("输出必须恰好包含一条最新记录")
        payload = payload[0]
    else:
        payload = _load_json(output_text, invariant.output)
        if isinstance(payload, list):
            payload = _json_object_rows(payload, invariant.output)
            if len(payload) != 1:
                raise InvariantEvaluationError("输出必须恰好包含一条最新记录")
            payload = payload[0]
    if PurePosixPath(invariant.output).suffix.lower() == ".csv" and isinstance(payload, dict):
        template = candidates[0]
        payload = {key: _coerce_scalar_like(value, template.get(key)) for key, value in payload.items()}
    return candidates[0], payload


def _eval_left_join(invariant, workspace, *, synthesize: bool = False) -> tuple[Any, Any]:
    if len(invariant.inputs) != 2:
        raise InvariantEvaluationError("left_join_keys_match 只接受两个输入文件")
    left = _rows(_read_text(workspace, invariant.inputs[0]), invariant.inputs[0])
    right = _rows(_read_text(workspace, invariant.inputs[1]), invariant.inputs[1])
    left_key = str(invariant.params["left_key"])
    right_key = str(invariant.params["right_key"])
    if any(left_key not in row for row in left) or any(right_key not in row for row in right):
        raise InvariantEvaluationError("连接输入缺少键字段")
    right_counts = Counter(str(row[right_key]) for row in right)
    if any(count > 1 for count in right_counts.values()):
        raise InvariantEvaluationError("右表连接键重复，无法保持左连接语义")
    right_by_key = {str(row[right_key]): row[right_key] for row in right}
    right_keys = set(right_counts)
    positive_rows = []
    key_pairs = []
    for row in left:
        key = str(row[left_key])
        matched = right_by_key.get(key) if key in right_keys else None
        positive_rows.append({left_key: row[left_key], right_key: matched})
        key_pairs.append((key, None if matched is None else str(matched)))
    expected = sorted(key_pairs)
    if synthesize:
        return positive_rows, None
    output = _rows(_read_text(workspace, invariant.output), invariant.output)
    if any(left_key not in row for row in output):
        raise InvariantEvaluationError("输出缺少左连接键字段")
    actual = sorted(
        (str(row[left_key]), None if row.get(right_key) is None else str(row[right_key]))
        for row in output
    )
    return expected, actual


def _eval_projection(invariant, workspace, *, synthesize: bool = False) -> tuple[Any, Any]:
    if len(invariant.inputs) != 1:
        raise InvariantEvaluationError("field_projection_matches 只接受一个输入文件")
    selector = invariant.params.get("selector")
    if selector is not None and selector not in PROJECTION_SELECTORS:
        raise InvariantEvaluationError(f"未知 projection selector: {selector}")
    fields = invariant.params.get("fields")
    if not isinstance(fields, list) or not fields or not all(isinstance(item, str) and item for item in fields):
        raise InvariantEvaluationError("fields 必须是非空字符串数组")
    source = _rows(_read_text(workspace, invariant.inputs[0]), invariant.inputs[0])
    if any(any(field not in row for field in fields) for row in source):
        raise InvariantEvaluationError("投影字段在输入中缺失")
    expected = [{field: row[field] for field in fields} for row in source]
    if synthesize:
        return expected, None
    output = _rows(_read_text(workspace, invariant.output), invariant.output)
    if any(any(field not in row for field in fields) for row in output):
        raise InvariantEvaluationError("投影字段在输出中缺失")
    actual = [{field: row[field] for field in fields} for row in output]
    if PurePosixPath(invariant.output).suffix.lower() == ".csv" and len(actual) == len(expected):
        actual = [
            {field: _coerce_scalar_like(row[field], expected_row[field]) for field in fields}
            for row, expected_row in zip(actual, expected)
        ]
    return expected, actual


_EVALUATORS = {
    "csv_sum_matches": _eval_csv_sum,
    "json_group_sum_matches": _eval_json_group_sum,
    "ordered_latest_rows_match": _eval_ordered_latest,
    "left_join_keys_match": _eval_left_join,
    "field_projection_matches": _eval_projection,
}


def _run_evaluator(invariant, workspace: str | Path | None, *, synthesize: bool) -> tuple[Any, Any]:
    evaluator = _EVALUATORS.get(invariant.op)
    if evaluator is None:
        raise InvariantEvaluationError(f"未知关系算子: {invariant.op}")
    return evaluator(invariant, workspace, synthesize=synthesize)


def synthesize_invariant_output(invariant, workspace: str | Path | None) -> Any:
    """用同一受控求值器从输入推导可直接落盘的正面输出。"""
    expected, _ = _run_evaluator(invariant, workspace, synthesize=True)
    return _canonical(expected)


def synthesize_invariant_text(invariant, workspace: str | Path | None) -> str:
    """把正面输出序列化为求值器可直接读回的文本。

    CSV 输出按算子字段名生成表头；其余算子写 JSON，标量求和写纯文本。
    序列化只服务 oracle 正面样本，不进入正式题面或评测事实。
    """
    value = synthesize_invariant_output(invariant, workspace)
    suffix = PurePosixPath(invariant.output).suffix.lower()
    if invariant.op == "csv_sum_matches" and not invariant.params.get("output_column"):
        return str(value)
    if suffix != ".csv":
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    if invariant.op == "csv_sum_matches":
        column = str(invariant.params["output_column"])
        rows = [{column: value}]
        fieldnames = [column]
    elif invariant.op == "json_group_sum_matches":
        group_by = str(invariant.params["group_by"])
        output_field = str(invariant.params.get("output_field") or invariant.params["sum_field"])
        fieldnames = [group_by, output_field]
        rows = [{group_by: key, output_field: amount} for key, amount in value.items()]
    elif invariant.op == "ordered_latest_rows_match":
        rows = [value]
        fieldnames = list(value)
    elif invariant.op == "left_join_keys_match":
        fieldnames = [str(invariant.params["left_key"]), str(invariant.params["right_key"])]
        rows = value
    else:
        fieldnames = [str(field) for field in invariant.params["fields"]]
        rows = value
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def evaluate_invariants(case: TestCase, workspace: str | Path | None) -> list[dict]:
    results: list[dict] = []
    for invariant in case.invariants or []:
        expected = actual = None
        detail = ""
        try:
            expected, actual = _run_evaluator(invariant, workspace, synthesize=False)
            passed = _canonical(expected) == _canonical(actual)
            if not passed:
                detail = "关系断言结果不一致"
        except InvariantEvaluationError as exc:
            passed = False
            detail = str(exc)
        results.append(
            {
                "assertion": {
                    "path": invariant.output,
                    "op": invariant.op,
                    "value": invariant.params,
                    "weight": 1.0,
                    "invariant_id": invariant.id,
                },
                "source": "invariant",
                "invariant_id": invariant.id,
                "op": invariant.op,
                "passed": passed,
                "expected": _canonical(expected),
                "actual": _canonical(actual),
                "evidence_span": f"invariant:{invariant.id}",
                "detail": detail,
            }
        )
    return results
