"""RM-07 MCP 工具描述层：协议映射、目录完整性与执行前拦截（全离线）。"""

import copy
import json

import pytest

from src.engine.mcp import MCPToolCatalog, openai_tools_to_mcp
from src.engine.tools import TOOL_SCHEMAS, Sandbox, validate_tool_arguments


def tool(name="lookup", **overrides):
    payload = {
        "name": name,
        "title": "Lookup",
        "description": "查询记录",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"active": {"type": "boolean"}},
                        "required": ["active"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
        "_meta": {"server": "fixture"},
    }
    payload.update(overrides)
    return payload


def response(*tools, **result_overrides):
    result = {"tools": list(tools)}
    result.update(result_overrides)
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def catalog(*tools):
    return MCPToolCatalog.from_tools_list(response(*tools))


def test_tools_list_maps_to_openai_without_losing_schema():
    original = tool()
    payload = response(original)
    before = copy.deepcopy(payload)
    mapped = MCPToolCatalog.from_tools_list(payload).to_openai_tools()
    assert mapped == [{
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "查询记录",
            "parameters": original["inputSchema"],
        },
    }]
    assert payload == before


def test_openai_round_trip_preserves_builtin_descriptions():
    for name, schema in TOOL_SCHEMAS.items():
        converted = openai_tools_to_mcp([schema])
        restored = MCPToolCatalog(converted).to_openai_tools()
        assert restored == [schema]


def test_mcp_export_preserves_annotations_and_extensions():
    exported = catalog(tool()).to_mcp_tools()
    assert exported[0]["annotations"] == {"readOnlyHint": True}
    assert exported[0]["_meta"] == {"server": "fixture"}
    assert exported[0]["title"] == "Lookup"


def test_catalog_and_exports_do_not_mutate_validation_contract():
    source = tool()
    instance = catalog(source)
    source["inputSchema"]["required"] = []
    exported = instance.to_openai_tools()
    exported[0]["function"]["parameters"]["required"] = []
    mcp_export = instance.to_mcp_tools()
    mcp_export[0]["inputSchema"]["required"] = []
    assert instance.intercept({"name": "lookup", "arguments": {}}).allowed is False


def test_result_object_is_accepted_without_jsonrpc_envelope():
    instance = MCPToolCatalog.from_tools_list({"tools": [tool()]})
    assert instance.intercept({"name": "lookup", "arguments": {"query": "x"}}).allowed is True


@pytest.mark.parametrize("payload", [
    None,
    [],
    {},
    {"result": None},
    {"result": {"tools": []}},
    {"jsonrpc": "2.0", "tools": []},
    {"result": {}},
    {"result": {"tools": {}}},
    {"jsonrpc": "1.0", "result": {"tools": []}},
    {"error": {"code": -32603, "message": "boom"}},
    {"tools": [tool()], "nextCursor": 3},
])
def test_malformed_tools_list_fails_closed(payload):
    with pytest.raises(ValueError):
        MCPToolCatalog.from_tools_list(payload)


@pytest.mark.parametrize("bad_tool", [
    None,
    {},
    {"name": ""},
    {"name": " lookup"},
    {"name": "x" * 129},
    {"name": "lookup", "description": 3},
    {"name": "lookup", "inputSchema": []},
    {"name": "lookup", "inputSchema": {"type": "array"}},
    {"name": "lookup", "inputSchema": {"type": "object"}, "annotations": []},
    {"name": "lookup", "inputSchema": {"type": "object"}, "outputSchema": []},
    {"name": "lookup", "inputSchema": {"type": "object"}, "outputSchema": {"type": "array"}},
])
def test_malformed_tool_description_is_rejected(bad_tool):
    with pytest.raises(ValueError):
        MCPToolCatalog([bad_tool])


def test_duplicate_and_case_colliding_names_are_rejected():
    with pytest.raises(ValueError, match="重复或大小写冲突"):
        MCPToolCatalog([tool("Lookup"), tool("lookup")])


def test_paginated_catalog_denies_calls_until_complete():
    partial = MCPToolCatalog.from_tools_list(response(tool(), nextCursor="page-2"))
    assert partial.complete is False
    with pytest.raises(AttributeError):
        partial.complete = True
    decision = partial.intercept({"name": "lookup", "arguments": {"query": "x"}})
    assert decision.allowed is False
    assert "尚未完整加载" in decision.violations[0]


def test_empty_cursor_still_marks_catalog_incomplete():
    partial = MCPToolCatalog.from_tools_list(response(tool(), nextCursor=""))
    assert partial.complete is False
    assert partial.intercept({"name": "lookup", "arguments": {"query": "x"}}).allowed is False


def test_valid_call_is_allowed_and_decision_is_json_serializable():
    decision = catalog(tool()).intercept({
        "name": "lookup",
        "arguments": {"query": "a", "limit": 3, "filters": [{"active": True}]},
    })
    assert decision.allowed is True
    assert decision.violations == ()
    assert json.loads(json.dumps(decision.as_dict()))["allowed"] is True


@pytest.mark.parametrize("call", [
    None,
    [],
    {},
    {"name": 3},
    {"name": "unknown", "arguments": {}},
    {"name": "lookup"},
    {"name": "lookup", "arguments": []},
    {"name": "lookup", "arguments": '{"query":"a"}'},
    {"name": "lookup", "arguments": {"query": ""}},
    {"name": "lookup", "arguments": {"query": "a", "limit": True}},
    {"name": "lookup", "arguments": {"query": "a", "limit": 0}},
    {"name": "lookup", "arguments": {"query": "a", "limit": 21}},
    {"name": "lookup", "arguments": {"query": "a", "extra": 1}},
    {"name": "lookup", "arguments": {"query": "a", "filters": [{}]}},
    {"name": "lookup", "arguments": {"query": "a", "filters": [{"active": 1}]}},
])
def test_invalid_calls_are_intercepted(call):
    decision = catalog(tool()).intercept(call)
    assert decision.allowed is False
    assert decision.violations


def test_external_schema_is_used_instead_of_same_named_builtin():
    external = tool("file_read", inputSchema={
        "type": "object",
        "properties": {"record_id": {"type": "integer"}},
        "required": ["record_id"],
        "additionalProperties": False,
    })
    instance = catalog(external)
    assert instance.intercept({"name": "file_read", "arguments": {"record_id": 7}}).allowed
    assert validate_tool_arguments("file_read", {"record_id": 7}, external["inputSchema"]) == []
    assert validate_tool_arguments("file_read", {"record_id": 7})


def test_unsupported_schema_constraint_blocks_instead_of_silently_ignoring():
    unsupported = tool(inputSchema={
        "type": "object",
        "properties": {"query": {"$ref": "#/$defs/query"}},
        "$defs": {"query": {"type": "string"}},
    })
    decision = catalog(unsupported).intercept({"name": "lookup", "arguments": {"query": "a"}})
    assert decision.allowed is False
    assert any("未支持约束" in item for item in decision.violations)


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"optional": {"$ref": "#/$defs/value"}}},
    {"type": "object", "properties": {"optional": {"type": "string", "minLength": {}}}},
    {"type": "object", "additionalProperties": 1},
    {"type": "object", "properties": {"optional": {"type": "array", "uniqueItems": "false"}}},
])
def test_unused_or_root_malformed_schema_branches_fail_closed(schema):
    decision = catalog(tool(inputSchema=schema)).intercept({"name": "lookup", "arguments": {}})
    assert decision.allowed is False
    assert decision.violations


def test_cyclic_schema_returns_violation_not_exception():
    schema = {"type": "object", "properties": {}}
    schema["properties"]["loop"] = schema
    decision = catalog(tool(inputSchema=schema)).intercept({"name": "lookup", "arguments": {}})
    assert decision.allowed is False
    assert any("嵌套超过 32 层" in item for item in decision.violations)


def test_malformed_schema_bounds_return_violation_not_exception():
    malformed = tool(inputSchema={
        "type": "object",
        "properties": {"query": {"type": "string", "minLength": {}}},
    })
    decision = catalog(malformed).intercept({"name": "lookup", "arguments": {"query": "a"}})
    assert decision.allowed is False
    assert any("结构非法" in item for item in decision.violations)


def test_interception_never_invokes_sandbox(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("描述层不得执行工具")

    monkeypatch.setattr(Sandbox, "invoke", forbidden)
    assert catalog(tool()).intercept({"name": "lookup", "arguments": {"query": "a"}}).allowed


def test_openai_name_that_cannot_round_trip_is_rejected():
    instance = catalog(tool("mcp.lookup"))
    with pytest.raises(ValueError, match="无法无损映射"):
        instance.to_openai_tools()


@pytest.mark.parametrize("tools", [
    None,
    {},
    [None],
    [{"type": "other", "function": {}}],
    [{"type": "function", "function": None}],
    [{"type": "function", "function": {"name": "bad.name", "parameters": {"type": "object"}}}],
    [{"type": "function", "function": {"name": "ok", "description": 1, "parameters": {"type": "object"}}}],
    [{"type": "function", "function": {"name": "ok", "parameters": {"type": "array"}}}],
    [
        {"type": "function", "function": {"name": "ok", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "OK", "parameters": {"type": "object"}}},
    ],
])
def test_malformed_openai_tools_fail_closed(tools):
    with pytest.raises(ValueError):
        openai_tools_to_mcp(tools)
