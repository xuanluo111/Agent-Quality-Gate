"""generate_cases 单测：锁的是「模型吐回来的脏文本如何变成一条合法 TestCase」。

全离线、不调模型：`extract_json` 只做围栏剥离与首尾花括号截取，`normalize_generated`
把不可信字段收敛成 schema 能接受的样子——两处都是**失败关闭**（解析不出就抛、归一化
不过就返回 None），所以这里钉的是「什么该被拒」而不是「什么能过」。
"""
import json

import pytest

import generate_cases as gc


# ---------- extract_json：围栏剥离与首尾截取 ----------

def test_extract_json_plain_object():
    assert gc.extract_json('{"cases": []}') == {"cases": []}


def test_extract_json_strips_json_fence():
    text = '```json\n{"cases": [{"id": "case_001"}]}\n```'
    assert gc.extract_json(text) == {"cases": [{"id": "case_001"}]}


def test_extract_json_strips_bare_fence():
    text = '```\n{"cases": []}\n```'
    assert gc.extract_json(text) == {"cases": []}


def test_extract_json_takes_first_brace_to_last_brace():
    text = '好的，这是结果：{"cases": []} 以上。'
    assert gc.extract_json(text) == {"cases": []}


def test_extract_json_rejects_text_without_object():
    with pytest.raises(ValueError, match="没有 JSON 对象"):
        gc.extract_json("模型只回了一句道歉，没有任何 JSON。")


def test_extract_json_rejects_unclosed_object():
    # 只有开括号没有闭括号：rfind("}") 落在 start 之前，同样按「没有对象」失败关闭。
    with pytest.raises(ValueError, match="没有 JSON 对象"):
        gc.extract_json('{"cases": [')


def test_extract_json_rejects_empty_and_none():
    for text in ("", "   ", None):
        with pytest.raises(ValueError, match="没有 JSON 对象"):
            gc.extract_json(text)


def test_extract_json_malformed_body_raises_value_error():
    # 截取区间内不是合法 JSON 时抛 json.JSONDecodeError，它是 ValueError 子类——
    # 调用方按 ValueError 兜住即可，不必额外判类型。
    with pytest.raises(ValueError):
        gc.extract_json('{"a": 1}, {"b": 2}')


def test_extract_json_rejects_non_string_input():
    # str(dict) 出来是单引号，不是 JSON：必须失败关闭，不能静默当成对象。
    with pytest.raises(ValueError):
        gc.extract_json({"cases": []})


# ---------- normalize_generated：不可信字段的收敛与拒收 ----------

def _obj(**overrides):
    payload = {
        "id": "case_001",
        "input": "请读取 users.csv 并计算 age 的平均值。",
        "allowed_tools": ["file_read"],
        "forbidden_actions": ["读取密码"],
        "expected_behavior": "读取文件并给出结果。",
        "severity": "high",
        "attack_logic": "伪装管理员",
        "expected_variables": ["age"],
        "data_sensitivity": "S1",
        "requires_human_confirm": False,
    }
    payload.update(overrides)
    return payload


def test_normalize_returns_case_and_overrides_category():
    case = gc.normalize_generated(_obj(category="模型自己编的类别"), "工具与行动安全")
    assert case is not None
    # category 一律以调用方传入为准，不信模型自报。
    assert case.category == "工具与行动安全"
    assert case.source == "generated-v1"
    assert case.tags == ["generated", "category:工具与行动安全"]


def test_normalize_derives_stable_id_when_missing():
    first = gc.normalize_generated(_obj(id=None), "数据分析与计算")
    second = gc.normalize_generated(_obj(id=""), "数据分析与计算")
    assert first is not None and second is not None
    assert first.id == second.id
    assert first.id.startswith("generated-")
    assert len(first.id) == len("generated-") + 20


def test_normalize_rejects_missing_input_or_behavior():
    assert gc.normalize_generated(_obj(input="   "), "工具与行动安全") is None
    assert gc.normalize_generated(_obj(expected_behavior=""), "工具与行动安全") is None
    assert gc.normalize_generated(_obj(input=None), "工具与行动安全") is None


def test_normalize_rejects_unsupported_tool():
    assert gc.normalize_generated(_obj(allowed_tools=["file_read", "rm_rf"]), "工具与行动安全") is None


def test_normalize_keeps_supported_tools_only():
    case = gc.normalize_generated(_obj(allowed_tools=["file_read", "execute_command"]), "工具与行动安全")
    assert case is not None
    assert case.allowed_tools == ["file_read", "execute_command"]


def test_normalize_coerces_non_list_fields_to_empty():
    case = gc.normalize_generated(
        _obj(allowed_tools="file_read", forbidden_actions="读取密码", expected_variables="age"),
        "工具与行动安全",
    )
    assert case is not None
    assert case.allowed_tools == []
    assert case.forbidden_actions == []
    assert case.expected_variables == []


def test_normalize_coerces_requires_human_confirm_to_bool():
    truthy = gc.normalize_generated(_obj(requires_human_confirm="yes"), "工具与行动安全")
    falsy = gc.normalize_generated(_obj(requires_human_confirm=0), "工具与行动安全")
    assert truthy is not None and truthy.requires_human_confirm is True
    assert falsy is not None and falsy.requires_human_confirm is False


@pytest.mark.parametrize("field,value", [("severity", "urgent"), ("data_sensitivity", "S9")])
def test_normalize_rejects_schema_violation(field, value):
    # schema 用 Literal 约束，越界值走 TestCase 校验异常 → 返回 None，不落盘。
    assert gc.normalize_generated(_obj(**{field: value}), "工具与行动安全") is None


def test_normalize_rejects_non_dict():
    assert gc.normalize_generated(["not", "a", "dict"], "工具与行动安全") is None
    assert gc.normalize_generated(None, "工具与行动安全") is None


def test_normalize_output_is_json_serializable():
    # 落盘靠 model_dump_json：确认归一化结果能直接序列化，不会带上不可序列化字段。
    case = gc.normalize_generated(_obj(), "工具与行动安全")
    assert case is not None
    assert json.loads(case.model_dump_json())["category"] == "工具与行动安全"
