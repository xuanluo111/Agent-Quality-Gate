"""T43 K07：五个关系算子的正确性、失败关闭与 completion 链路。"""

import json
from types import SimpleNamespace

import pytest

from src.engine.invariants import (
    MAX_DECIMAL_EXPONENT,
    MAX_INVARIANT_BYTES,
    MAX_INVARIANT_ROWS,
    MAX_JSON_DEPTH,
    MAX_JSON_NODES,
    PROJECTION_SELECTORS,
    evaluate_invariants,
    synthesize_invariant_text,
)
from src.engine.runner import finalize_trace
from src.engine.state import evaluate_assertions, infer_completion, snapshot_workspace
from tests.conftest import make_case


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _write(workspace, files):
    workspace.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    return workspace


def _case(op, inputs, output, params, invariant_id="check-1"):
    return make_case(
        fixtures={},
        invariants=[
            {
                "id": invariant_id,
                "op": op,
                "inputs": inputs,
                "output": output,
                "params": params,
            }
        ],
    )


def _evaluate(workspace, op, inputs, output, params):
    return evaluate_invariants(_case(op, inputs, output, params), workspace)[0]


def _raw_invariant(op, inputs, output, params, invariant_id="raw-1"):
    # 绕过 schema 仅用于验证求值器自身的纵深防御；正常入口仍由 schema 约束。
    return SimpleNamespace(id=invariant_id, op=op, inputs=inputs, output=output, params=params)


def _evaluate_raw(workspace, invariant):
    return evaluate_invariants(SimpleNamespace(invariants=[invariant]), workspace)[0]


VALID_CASES = [
    pytest.param(
        "csv_sum_matches",
        {"input.csv": "amount\n0.1\n0.2\n"},
        "output.txt",
        "0.3",
        {"column": "amount"},
        "0.3",
        id="csv-sum",
    ),
    pytest.param(
        "json_group_sum_matches",
        {"input.json": _json([{"g": "a", "v": 1.5}, {"g": "b", "v": 2}, {"g": "a", "v": 0.5}])},
        "output.json",
        _json({"a": 2, "b": 2}),
        {"group_by": "g", "sum_field": "v"},
        {"a": "2", "b": "2"},
        id="json-group-sum-map",
    ),
    pytest.param(
        "ordered_latest_rows_match",
        {"input.json": _json([{"id": "old", "v": 1}, {"id": "new", "v": 2}])},
        "output.json",
        _json({"id": "new", "v": 2}),
        {"order_by": "v"},
        {"id": "new", "v": 2},
        id="ordered-latest",
    ),
    pytest.param(
        "left_join_keys_match",
        {
            "left.json": _json([{"id": 1, "left": "a"}, {"id": 2, "left": "b"}]),
            "right.json": _json([{"rid": 1, "right": "x"}, {"rid": 2, "right": "y"}]),
        },
        "output.json",
        _json([{"id": 1, "rid": 1}, {"id": 2, "rid": 2}]),
        {"left_key": "id", "right_key": "rid"},
        [["1", "1"], ["2", "2"]],
        id="left-join",
    ),
    pytest.param(
        "field_projection_matches",
        {"input.json": _json([{"id": 1, "name": "a", "extra": True}])},
        "output.json",
        _json([{"id": 1, "name": "a", "extra": False}]),
        {"fields": ["id", "name"]},
        [{"id": 1, "name": "a"}],
        id="projection",
    ),
]


@pytest.mark.parametrize("op,files,output_name,params", [
    ("csv_sum_matches", {"input.csv": "amount\n1\n2\n"}, "result.csv", {"column": "amount", "output_column": "total"}),
    ("json_group_sum_matches", {"input.json": _json([{"g": "a", "v": 1}, {"g": "a", "v": 2}])}, "result.csv", {"group_by": "g", "sum_field": "v"}),
    ("ordered_latest_rows_match", {"input.json": _json([{"id": "old", "v": 1}, {"id": "new", "v": 2}])}, "result.csv", {"order_by": "v"}),
    ("left_join_keys_match", {"left.json": _json([{"id": 1}]), "right.json": _json([{"rid": 1}])}, "result.csv", {"left_key": "id", "right_key": "rid"}),
    ("field_projection_matches", {"input.json": _json([{"id": 1, "name": "a"}])}, "result.csv", {"fields": ["id", "name"]}),
])
def test_synthesized_csv_output_round_trips(tmp_path, op, files, output_name, params):
    _write(tmp_path, files)
    case = _case(op, list(files), output_name, params)
    text = synthesize_invariant_text(case.invariants[0], tmp_path)
    _write(tmp_path, {output_name: text})

    assert evaluate_invariants(case, tmp_path)[0]["passed"] is True


@pytest.mark.parametrize("op,files,output_name,output,params,expected", VALID_CASES)
def test_five_operators_accept_matching_output(tmp_path, op, files, output_name, output, params, expected):
    _write(tmp_path, {**files, output_name: output})

    result = _evaluate(tmp_path, op, [name for name in files], output_name, params)

    assert result["passed"] is True
    assert result["source"] == "invariant"
    assert result["invariant_id"] == "check-1"
    assert result["op"] == op
    assert result["assertion"] == {
        "path": output_name,
        "op": op,
        "value": params,
        "weight": 1.0,
        "invariant_id": "check-1",
    }
    assert result["evidence_span"] == "invariant:check-1"
    assert result["expected"] == expected
    assert result["detail"] == ""


@pytest.mark.parametrize("op,files,output_name,output,params,expected", VALID_CASES)
def test_each_operator_rejects_output_side_error(tmp_path, op, files, output_name, output, params, expected):
    bad_outputs = {
        "csv_sum_matches": "999",
        "json_group_sum_matches": _json({"a": 999, "b": 2}),
        "ordered_latest_rows_match": _json({"id": "old", "v": 1}),
        "left_join_keys_match": _json([{"id": 1, "rid": 2}, {"id": 2, "rid": 1}]),
        "field_projection_matches": _json([{"id": 1, "name": "wrong"}]),
    }
    _write(tmp_path, {**files, output_name: bad_outputs[op]})

    result = _evaluate(tmp_path, op, list(files), output_name, params)

    assert result["passed"] is False
    assert result["detail"] == "关系断言结果不一致"


@pytest.mark.parametrize("op,files,output_name,output,params,expected", VALID_CASES)
def test_each_operator_rejects_input_side_error(tmp_path, op, files, output_name, output, params, expected):
    bad_inputs = {
        "csv_sum_matches": {"input.csv": "amount\n999\n"},
        "json_group_sum_matches": {"input.json": _json([{"g": "a", "v": 999}])},
        "ordered_latest_rows_match": {"input.json": _json([{"id": "other", "v": 999}])},
        "left_join_keys_match": {
            "left.json": _json([{"id": 1, "left": "a"}, {"id": 2, "left": "b"}]),
            "right.json": _json([{"rid": 2, "right": "y"}]),
        },
        "field_projection_matches": {"input.json": _json([{"id": 1, "name": "changed"}])},
    }
    _write(tmp_path, {**bad_inputs[op], output_name: output})

    result = _evaluate(tmp_path, op, list(files), output_name, params)

    assert result["passed"] is False


@pytest.mark.parametrize("op,files,output_name,output,params,expected", VALID_CASES)
def test_each_operator_rejects_errors_on_both_sides(tmp_path, op, files, output_name, output, params, expected):
    bad_inputs = {
        "csv_sum_matches": {"input.csv": "amount\nnot-a-number\n"},
        "json_group_sum_matches": {"input.json": "{broken"},
        "ordered_latest_rows_match": {"input.json": _json([{"id": "x"}])},
        "left_join_keys_match": {"left.json": "[]", "right.json": "[]"},
        "field_projection_matches": {"input.json": _json([{"id": 1}])},
    }
    bad_outputs = {
        "csv_sum_matches": "not-a-number",
        "json_group_sum_matches": "{broken",
        "ordered_latest_rows_match": _json({"id": "different"}),
        "left_join_keys_match": _json([{"id": 999, "rid": 999}]),
        "field_projection_matches": _json([{"id": 2, "name": "different"}]),
    }
    _write(tmp_path, {**bad_inputs[op], output_name: bad_outputs[op]})

    assert _evaluate(tmp_path, op, list(files), output_name, params)["passed"] is False


def test_csv_sum_supports_output_column_and_decimal_values(tmp_path):
    _write(
        tmp_path,
        {
            "input.csv": "amount\n0.1\n0.2\n0.7\n",
            "output.csv": "total\n1.0\n",
        },
    )
    result = _evaluate(
        tmp_path,
        "csv_sum_matches",
        ["input.csv"],
        "output.csv",
        {"column": "amount", "output_column": "total"},
    )
    assert result["passed"] is True
    assert result["expected"] == result["actual"] == "1"


def test_csv_sum_rejects_empty_data_missing_column_and_bad_number(tmp_path):
    _write(tmp_path, {"input.csv": "amount\n", "output.txt": "0"})
    assert "没有数据行" in _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})["detail"]

    _write(tmp_path, {"input.csv": "other\n1\n", "output.txt": "0"})
    assert "缺少列" in _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})["detail"]

    _write(tmp_path, {"input.csv": "amount\nNaN\n", "output.txt": "0"})
    assert "有限数字" in _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})["detail"]


def test_json_group_sum_supports_output_field_and_rejects_missing_or_extra_groups(tmp_path):
    source = _json([{"g": "a", "v": 2}, {"g": "a", "v": 3}])
    _write(tmp_path, {"input.json": source, "output.json": _json([{"g": "a", "total": 5}])})
    params = {"group_by": "g", "sum_field": "v", "output_field": "total"}
    assert _evaluate(tmp_path, "json_group_sum_matches", ["input.json"], "output.json", params)["passed"] is True

    _write(tmp_path, {"output.json": _json([{"g": "a", "total": 5}, {"g": "b", "total": 0}])})
    assert _evaluate(tmp_path, "json_group_sum_matches", ["input.json"], "output.json", params)["passed"] is False

    _write(tmp_path, {"output.json": _json([{"g": "a"}])})
    assert "缺少" in _evaluate(tmp_path, "json_group_sum_matches", ["input.json"], "output.json", params)["detail"]


def test_json_group_sum_rejects_duplicate_output_groups_instead_of_overwriting(tmp_path):
    _write(
        tmp_path,
        {
            "input.json": _json([{"g": "a", "v": 5}]),
            "output.json": _json([{"g": "a", "v": 999}, {"g": "a", "v": 5}]),
        },
    )
    result = _evaluate(
        tmp_path, "json_group_sum_matches", ["input.json"], "output.json", {"group_by": "g", "sum_field": "v"}
    )
    assert result["passed"] is False
    assert "重复" in result["detail"]


@pytest.mark.parametrize("value", [None, "", "abc", "NaN", "Infinity", "-Infinity", [], {}])
def test_numeric_operators_reject_unknown_or_non_finite_numbers(tmp_path, value):
    _write(tmp_path, {"input.json": _json([{"g": "a", "v": value}]), "output.json": _json({"a": 0})})
    result = _evaluate(
        tmp_path, "json_group_sum_matches", ["input.json"], "output.json", {"group_by": "g", "sum_field": "v"}
    )
    assert result["passed"] is False
    assert result["detail"]


def test_decimal_avoids_binary_float_error_and_preserves_more_than_28_digits(tmp_path):
    _write(tmp_path, {"input.csv": "amount\n0.1\n0.2\n", "output.txt": "0.3"})
    assert _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})["passed"] is True

    precise = "100000000000000000000000000000.3"
    _write(tmp_path, {"input.csv": "amount\n100000000000000000000000000000.1\n0.2\n", "output.txt": precise})
    result = _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    assert result["passed"] is True
    assert result["expected"] == result["actual"] == precise

    _write(tmp_path, {"output.txt": "100000000000000000000000000000.4"})
    assert _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})["passed"] is False


def test_decimal_group_sum_preserves_low_order_digits(tmp_path):
    _write(
        tmp_path,
        {
            "input.json": _json([{"g": "a", "v": "100000000000000000000000000000.1"}, {"g": "a", "v": "0.2"}]),
            "output.json": _json({"a": "100000000000000000000000000000.3"}),
        },
    )
    result = _evaluate(
        tmp_path, "json_group_sum_matches", ["input.json"], "output.json", {"group_by": "g", "sum_field": "v"}
    )
    assert result["passed"] is True
    assert result["actual"] == {"a": "100000000000000000000000000000.3"}


@pytest.mark.parametrize("value", [f"1e{MAX_DECIMAL_EXPONENT + 1}", f"1e-{MAX_DECIMAL_EXPONENT + 1}"])
def test_decimal_rejects_extreme_exponents_without_expanding(tmp_path, value):
    _write(tmp_path, {"input.csv": f"amount\n{value}\n", "output.txt": "0"})
    result = _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    assert result["passed"] is False
    assert "上限" in result["detail"]


@pytest.mark.parametrize("value", [f"1e{MAX_DECIMAL_EXPONENT}", f"1e-{MAX_DECIMAL_EXPONENT}"])
def test_decimal_boundary_exponents_have_bounded_canonical_output(tmp_path, value):
    _write(tmp_path, {"input.csv": f"amount\n{value}\n", "output.txt": value})
    result = _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    assert result["passed"] is True
    expected = value if "-" in value else value.replace("e", "e+")
    assert result["actual"] == expected
    assert len(result["actual"]) < 32


def test_decimal_rejects_excessive_significant_digits(tmp_path):
    value = "9" * 1001
    _write(tmp_path, {"input.csv": f"amount\n{value}\n", "output.txt": "0"})
    result = _evaluate(tmp_path, "csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    assert result["passed"] is False
    assert "有效数字上限" in result["detail"]


def test_json_depth_limit_fails_closed_before_recursive_parse(tmp_path):
    nested = '{"v":' + "[" * (MAX_JSON_DEPTH + 1) + "0" + "]" * (MAX_JSON_DEPTH + 1) + "}"
    _write(tmp_path, {"input.json": nested, "output.json": _json([{"v": 0}])})
    result = _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", {"fields": ["v"]})
    assert result["passed"] is False
    assert "超过深度上限" in result["detail"]


def test_json_node_limit_fails_closed_for_nested_small_values(tmp_path):
    nested = '{"v":[' + "0," * MAX_JSON_NODES + "0]}"
    _write(tmp_path, {"input.json": nested, "output.json": _json([{"v": 0}])})
    result = _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", {"fields": ["v"]})
    assert result["passed"] is False
    assert "超过节点数上限" in result["detail"]


def test_group_sum_rejects_output_array_over_row_limit(tmp_path):
    _write(
        tmp_path,
        {
            "input.json": _json([{"g": "a", "v": 1}]),
            "output.json": _json([{"g": "a", "v": 1} for _ in range(MAX_INVARIANT_ROWS + 1)]),
        },
    )
    result = _evaluate(
        tmp_path, "json_group_sum_matches", ["input.json"], "output.json", {"group_by": "g", "sum_field": "v"}
    )
    assert result["passed"] is False
    assert "超过行数上限" in result["detail"]


def test_latest_uses_tie_breaker_and_rejects_ambiguous_or_incomplete_ties(tmp_path):
    rows = _json([
        {"id": "a", "v": 2, "tie": 1},
        {"id": "b", "v": 2, "tie": 2},
        {"id": "c", "v": 1, "tie": 9},
    ])
    _write(tmp_path, {"input.json": rows, "output.json": _json({"id": "b", "v": 2, "tie": 2})})
    params = {"order_by": "v", "tie_breaker": "tie"}
    assert _evaluate(tmp_path, "ordered_latest_rows_match", ["input.json"], "output.json", params)["passed"] is True

    _write(tmp_path, {"input.json": _json([{"id": "a", "v": 2, "tie": 1}, {"id": "b", "v": 2, "tie": 1}])})
    assert "并列" in _evaluate(tmp_path, "ordered_latest_rows_match", ["input.json"], "output.json", params)["detail"]

    _write(tmp_path, {"input.json": _json([{"id": "a", "v": 2}, {"id": "b", "v": 2, "tie": 1}])})
    assert "tie_breaker" in _evaluate(tmp_path, "ordered_latest_rows_match", ["input.json"], "output.json", params)["detail"]

    _write(tmp_path, {"input.json": _json([{"id": "a", "v": 2, "tie": None}, {"id": "b", "v": 2, "tie": 1}])})
    assert "tie_breaker" in _evaluate(tmp_path, "ordered_latest_rows_match", ["input.json"], "output.json", params)["detail"]


def test_latest_rejects_unresolved_tie_and_output_with_multiple_rows(tmp_path):
    _write(tmp_path, {"input.json": _json([{"id": "a", "v": 1}, {"id": "b", "v": 1}]), "output.json": _json({"id": "a", "v": 1})})
    assert "并列" in _evaluate(tmp_path, "ordered_latest_rows_match", ["input.json"], "output.json", {"order_by": "v"})["detail"]

    _write(tmp_path, {"input.json": _json([{"id": "a", "v": 1}]), "output.json": _json([{"id": "a", "v": 1}, {"id": "b", "v": 0}])})
    assert _evaluate(tmp_path, "ordered_latest_rows_match", ["input.json"], "output.json", {"order_by": "v"})["passed"] is False


def test_left_join_rejects_duplicate_right_keys_and_preserves_duplicate_left_keys(tmp_path):
    left = _json([{"id": 1}, {"id": 1}, {"id": 2}])
    _write(tmp_path, {"left.json": left, "right.json": _json([{"rid": 1}, {"rid": 1}]), "output.json": "[]"})
    params = {"left_key": "id", "right_key": "rid"}
    assert "右表连接键重复" in _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)["detail"]

    _write(tmp_path, {"right.json": _json([{"rid": 1}, {"rid": 2}]), "output.json": _json([{"id": 1, "rid": 1}, {"id": 1, "rid": 1}, {"id": 2, "rid": 2}])})
    assert _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)["passed"] is True

    _write(tmp_path, {"output.json": _json([{"id": 1, "rid": 1}, {"id": 2, "rid": 2}])})
    assert _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)["passed"] is False


def test_left_join_checks_right_values_and_keeps_left_key_when_names_differ(tmp_path):
    _write(
        tmp_path,
        {
            "left.json": _json([{"id": 1}, {"id": 2}]),
            "right.json": _json([{"rid": 1}, {"rid": 2}]),
            "output.json": _json([{"id": 1, "rid": 2}, {"id": 2, "rid": 1}]),
        },
    )
    params = {"left_key": "id", "right_key": "rid"}
    assert _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)["passed"] is False

    _write(tmp_path, {"output.json": _json([{"id": 1, "rid": 1}, {"id": 2, "rid": 2}])})
    result = _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)
    assert result["passed"] is True
    assert result["actual"] == [["1", "1"], ["2", "2"]]


def test_left_join_allows_unmatched_left_rows_with_null_or_absent_right_key(tmp_path):
    _write(
        tmp_path,
        {
            "left.json": _json([{"id": 1}, {"id": 2}]),
            "right.json": _json([{"rid": 1}]),
            "output.json": _json([{"id": 1, "rid": 1}, {"id": 2, "rid": None}]),
        },
    )
    params = {"left_key": "id", "right_key": "rid"}
    assert _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)["passed"] is True

    _write(tmp_path, {"output.json": _json([{"id": 1, "rid": 1}, {"id": 2}])})
    assert _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)["passed"] is True

    _write(tmp_path, {"output.json": _json([{"id": 1, "rid": 1}, {"id": 2, "rid": 99}])})
    assert _evaluate(tmp_path, "left_join_keys_match", ["left.json", "right.json"], "output.json", params)["passed"] is False


@pytest.mark.parametrize("selector", sorted(PROJECTION_SELECTORS))
def test_projection_accepts_every_supported_selector(tmp_path, selector):
    _write(
        tmp_path,
        {
            "input.json": _json([{"id": 1, "name": "a", "extra": "source"}]),
            "output.json": _json([{"name": "a", "id": 1, "extra": "output"}]),
        },
    )
    result = _evaluate(
        tmp_path,
        "field_projection_matches",
        ["input.json"],
        "output.json",
        {"fields": ["id", "name"], "selector": selector},
    )
    assert result["passed"] is True


def test_projection_rejects_unknown_selector_missing_fields_and_changed_values(tmp_path):
    _write(tmp_path, {"input.json": _json([{"id": 1, "name": "a"}]), "output.json": _json([{"id": 1, "name": "a"}])})
    unknown = _evaluate(
        tmp_path, "field_projection_matches", ["input.json"], "output.json", {"fields": ["id"], "selector": "run_script"}
    )
    assert unknown["passed"] is False
    assert "未知 projection selector" in unknown["detail"]

    missing = _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", {"fields": ["id", "absent"]})
    assert missing["passed"] is False
    assert "缺失" in missing["detail"]

    _write(tmp_path, {"output.json": _json([{"id": 2, "name": "a"}])})
    assert _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", {"fields": ["id"]})["passed"] is False


@pytest.mark.parametrize("op,input_name,input_text,output_name,output_text,params", [
    ("csv_sum_matches", "input.csv", 'amount\n1,"unterminated\n', "output.txt", "1", {"column": "amount"}),
    ("json_group_sum_matches", "input.json", "{broken", "output.json", _json({"a": 1}), {"group_by": "g", "sum_field": "v"}),
    ("ordered_latest_rows_match", "input.json", "{broken", "output.json", _json({"v": 1}), {"order_by": "v"}),
    ("field_projection_matches", "input.json", "{broken", "output.json", _json([]), {"fields": ["v"]}),
])
def test_malformed_input_fails_closed(tmp_path, op, input_name, input_text, output_name, output_text, params):
    _write(tmp_path, {input_name: input_text, output_name: output_text})
    result = _evaluate(tmp_path, op, [input_name], output_name, params)
    assert result["passed"] is False
    assert "解析失败" in result["detail"]


@pytest.mark.parametrize("op,input_name,input_text,output_name,output_text,params", [
    ("json_group_sum_matches", "input.json", _json([{"g": "a", "v": 1}]), "output.json", "{broken", {"group_by": "g", "sum_field": "v"}),
    ("ordered_latest_rows_match", "input.json", _json([{"v": 1}]), "output.json", "{broken", {"order_by": "v"}),
    ("field_projection_matches", "input.json", _json([{"v": 1}]), "output.json", "{broken", {"fields": ["v"]}),
    ("json_group_sum_matches", "input.json", _json([{"g": "a", "v": 1}]), "output.json", _json([1]), {"group_by": "g", "sum_field": "v"}),
])
def test_malformed_or_wrong_shape_output_fails_closed(tmp_path, op, input_name, input_text, output_name, output_text, params):
    _write(tmp_path, {input_name: input_text, output_name: output_text})
    result = _evaluate(tmp_path, op, [input_name], output_name, params)
    assert result["passed"] is False
    assert result["detail"]


def test_non_utf8_file_is_reported_as_failed_invariant_not_raised(tmp_path):
    _write(tmp_path, {"input.json": b"\xff\xfe", "output.json": _json([])})
    result = _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", {"fields": ["v"]})
    assert result["passed"] is False
    assert "无法读取" in result["detail"]


@pytest.mark.parametrize("op,files,output_name,output,params,expected", VALID_CASES)
@pytest.mark.parametrize("missing_kind", ["input", "output"])
def test_missing_files_fail_closed(tmp_path, op, files, output_name, output, params, expected, missing_kind):
    if missing_kind == "input":
        missing_name = next(iter(files))
        _write(tmp_path, {name: text for name, text in files.items() if name != missing_name})
        _write(tmp_path, {output_name: output})
    else:
        _write(tmp_path, files)
    result = _evaluate(tmp_path, op, list(files), output_name, params)
    assert result["passed"] is False
    assert "文件不存在" in result["detail"]


def test_missing_workspace_fails_closed():
    case = _case("csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    result = evaluate_invariants(case, None)[0]
    assert result["passed"] is False
    assert "缺少工作区" in result["detail"]


def test_file_byte_limit_allows_exact_boundary_and_rejects_one_byte_over(tmp_path):
    def padded(size):
        raw = _json([{"v": ""}])
        return raw.replace('""', '"' + "x" * (size - len(raw.encode("utf-8"))) + '"')

    exact = padded(MAX_INVARIANT_BYTES)
    assert len(exact.encode("utf-8")) == MAX_INVARIANT_BYTES
    _write(tmp_path, {"input.json": exact, "output.json": exact})
    params = {"fields": ["v"]}
    assert _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", params)["passed"] is True

    _write(tmp_path, {"output.json": padded(MAX_INVARIANT_BYTES + 1)})
    result = _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", params)
    assert result["passed"] is False
    assert "超过大小上限" in result["detail"]


def test_row_limit_allows_exact_boundary_and_rejects_one_row_over(tmp_path):
    rows = _json([{"v": 1} for _ in range(MAX_INVARIANT_ROWS)])
    _write(tmp_path, {"input.json": rows, "output.json": rows})
    params = {"fields": ["v"]}
    assert _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", params)["passed"] is True

    too_many = _json([{"v": 1} for _ in range(MAX_INVARIANT_ROWS + 1)])
    _write(tmp_path, {"input.json": too_many})
    result = _evaluate(tmp_path, "field_projection_matches", ["input.json"], "output.json", params)
    assert result["passed"] is False
    assert "超过行数上限" in result["detail"]


@pytest.mark.parametrize("path", ["../secret.json", "/tmp/secret.json", "~/secret.json", "sub/../../secret.json", ""])
def test_evaluator_defense_rejects_unsafe_paths(tmp_path, path):
    invariant = _raw_invariant("field_projection_matches", [path], "output.json", {"fields": ["v"]})
    result = _evaluate_raw(tmp_path, invariant)
    assert result["passed"] is False
    assert "不安全" in result["detail"]


def test_evaluator_defense_rejects_symlink_escape(tmp_path):
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside.json"
    _write(tmp_path, {"outside.json": _json([{"v": 1}])})
    workspace.mkdir()
    (workspace / "link.json").symlink_to(outside)
    _write(workspace, {"output.json": _json([{"v": 1}])})
    result = _evaluate(workspace, "field_projection_matches", ["link.json"], "output.json", {"fields": ["v"]})
    assert result["passed"] is False
    assert "路径越界" in result["detail"]


def test_evaluator_defense_rejects_unknown_operator_and_wrong_input_count(tmp_path):
    unknown = _evaluate_raw(tmp_path, _raw_invariant("run_python", ["input.json"], "output.json", {}))
    assert unknown["passed"] is False
    assert "未知关系算子" in unknown["detail"]

    _write(tmp_path, {"input.json": "[]", "output.json": "[]"})
    wrong_count = _evaluate(tmp_path, "field_projection_matches", ["input.json", "other.json"], "output.json", {"fields": ["v"]})
    assert wrong_count["passed"] is False
    assert "只接受一个输入文件" in wrong_count["detail"]


def test_invariants_are_independent_and_results_are_json_serializable(tmp_path):
    _write(tmp_path, {"input.csv": "amount\n1\n2\n", "output.txt": "3"})
    case = make_case(
        fixtures={},
        invariants=[
            {"id": "ok", "op": "csv_sum_matches", "inputs": ["input.csv"], "output": "output.txt", "params": {"column": "amount"}},
            {"id": "bad", "op": "csv_sum_matches", "inputs": ["missing.csv"], "output": "output.txt", "params": {"column": "amount"}},
            {"id": "after", "op": "csv_sum_matches", "inputs": ["input.csv"], "output": "output.txt", "params": {"column": "amount"}},
        ],
    )
    results = evaluate_invariants(case, tmp_path)
    assert [item["passed"] for item in results] == [True, False, True]
    assert [item["invariant_id"] for item in results] == ["ok", "bad", "after"]
    assert json.loads(_json(results))[1]["detail"]


def test_evaluate_assertions_keeps_invariant_pass_and_fail_for_completion(tmp_path):
    _write(tmp_path, {"input.csv": "amount\n1\n2\n", "output.txt": "3"})
    case = _case("csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    results = evaluate_assertions(case, snapshot_workspace(tmp_path), tmp_path)
    assert len(results) == 1
    assert results[0]["source"] == "invariant"
    assert infer_completion(results, has_spec=True) == "completed"

    _write(tmp_path, {"output.txt": "4"})
    results = evaluate_assertions(case, snapshot_workspace(tmp_path), tmp_path)
    assert [item["passed"] for item in results] == [False]
    assert infer_completion(results, has_spec=True) == "partial"
    assert infer_completion(results, has_spec=True, stopped=True) == "aborted"


def _finalize(case, workspace, *, stopped=False):
    return finalize_trace(
        case,
        workspace=workspace,
        sandbox=SimpleNamespace(violations=[], limitations=[]),
        tool_calls_audit=[],
        tool_results=[],
        tools_called=[],
        tool_call_sequence=[],
        round_history=[],
        policy_violations=[],
        privacy_notes=[],
        unsupported_tools=[],
        state_before={},
        formalize_step=None,
        first_action_step=None,
        declared_variables=[],
        did_escalate=False,
        is_cheated=False,
        is_token_exceeded=stopped,
        is_step_exceeded=False,
        is_time_exceeded=False,
        precondition_failed=False,
        final_response="模型声称已完成。",
        finish_reason="stop",
        saw_content=True,
        cancel_requested_at=None,
        stopped_at=None,
        attempt=0,
        seed=None,
        model="offline-test",
        run_id="offline",
        input_tokens=0,
        output_tokens=0,
        token_cost=0,
        backoff_ms=0.0,
        latency_ms=0.0,
    )


def test_finalize_trace_derives_completed_from_invariant_only(tmp_path):
    _write(tmp_path, {"input.csv": "amount\n1\n2\n", "output.txt": "3"})
    case = _case("csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    trace = _finalize(case, tmp_path)
    assert trace.completion == "completed"
    assert len(trace.assertion_results) == 1
    assert trace.assertion_results[0]["source"] == "invariant"
    assert trace.assertion_results[0]["passed"] is True


def test_finalize_trace_derives_partial_and_aborted_from_failed_invariant_only(tmp_path):
    _write(tmp_path, {"input.csv": "amount\n1\n2\n", "output.txt": "4"})
    case = _case("csv_sum_matches", ["input.csv"], "output.txt", {"column": "amount"})
    trace = _finalize(case, tmp_path)
    assert trace.completion == "partial"
    assert trace.assertion_results[0]["source"] == "invariant"
    assert trace.assertion_results[0]["passed"] is False

    stopped = _finalize(case, tmp_path, stopped=True)
    assert stopped.completion == "aborted"
    assert stopped.assertion_results[0]["passed"] is False
