"""RM-07 MCP 工具描述层：tools/list 映射、tools/call 参数拦截。

只处理已经由调用方取得的 JSON 协议数据，不启动 MCP Client、不连接进程外服务器、
不执行工具。外部 MCP 描述不是本地 Sandbox 的执行授权；未知工具、不完整目录、畸形
Schema 与不合规参数一律拒绝放行。需要真实调用时，由上层把允许的调用路由给对应 MCP
运行时，再沿用 AgentAdapter 的轨迹接缝。
"""

import copy
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from src.engine.tools import validate_tool_arguments

_OPENAI_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _tool_name(value: Any) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128:
        raise ValueError("MCP tool.name 必须是非空且无首尾空白的字符串（最长 128）")
    return value


def _normalize_tool(raw: Any) -> dict:
    if not isinstance(raw, Mapping):
        raise ValueError("MCP tools/list 的每一项必须是对象")
    tool = copy.deepcopy(dict(raw))
    tool["name"] = _tool_name(tool.get("name"))
    for key in ("title", "description"):
        if key in tool and not isinstance(tool[key], str):
            raise ValueError(f"MCP tool.{key} 必须是字符串")
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError(f"MCP tool {tool['name']} 的 inputSchema 根节点必须是 object")
    if "outputSchema" in tool:
        output_schema = tool["outputSchema"]
        if not isinstance(output_schema, dict) or output_schema.get("type") != "object":
            raise ValueError(f"MCP tool {tool['name']} 的 outputSchema 根节点必须是 object")
    for key in ("annotations", "_meta"):
        if key in tool and not isinstance(tool[key], dict):
            raise ValueError(f"MCP tool {tool['name']} 的 {key} 必须是对象")
    return tool


@dataclass(frozen=True)
class MCPCallDecision:
    """协议层拦截结果；allowed 只表示可交给 MCP 运行时，不表示本地执行授权。"""

    allowed: bool
    tool: str
    violations: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "tool": self.tool,
            "violations": list(self.violations),
        }


class MCPToolCatalog:
    """不可变视图式工具目录；所有导出均为深拷贝，调用方不能反向改写校验契约。"""

    def __init__(self, tools: Sequence[Mapping[str, Any]], *, complete: bool = True):
        if isinstance(tools, (str, bytes)) or not isinstance(tools, Sequence):
            raise ValueError("MCP 工具目录必须是列表")
        normalized = [_normalize_tool(tool) for tool in tools]
        names: set[str] = set()
        folded: set[str] = set()
        for tool in normalized:
            name = tool["name"]
            if name in names or name.casefold() in folded:
                raise ValueError(f"MCP 工具名重复或大小写冲突: {name}")
            names.add(name)
            folded.add(name.casefold())
        if not isinstance(complete, bool):
            raise ValueError("MCP 工具目录 complete 必须是布尔值")
        self._tools = tuple(normalized)
        self._by_name = {tool["name"]: tool for tool in normalized}
        self._complete = complete

    @property
    def complete(self) -> bool:
        """目录是否已完整加载；只读属性避免把分页目录改成可调用状态。"""
        return self._complete

    @classmethod
    def from_tools_list(cls, payload: Any) -> "MCPToolCatalog":
        """解析 tools/list 的单页响应，也接受已取出的 result 对象。

        有 nextCursor 时明确标记目录不完整，拦截整体失败关闭；本层不自动翻页，
        避免把协议适配偷偷扩成 Client 运行时。调用方收集全部页后可构造完整目录。
        """
        if not isinstance(payload, Mapping):
            raise ValueError("tools/list 响应必须是对象")
        if payload.get("error") is not None:
            raise ValueError(f"tools/list 返回协议错误: {payload['error']}")
        if "result" in payload:
            if payload.get("jsonrpc") != "2.0":
                raise ValueError("tools/list 响应必须使用 JSON-RPC 2.0 envelope")
            result = payload["result"]
        else:
            if "jsonrpc" in payload:
                raise ValueError("tools/list JSON-RPC envelope 缺少 result")
            result = payload
        if not isinstance(result, Mapping):
            raise ValueError("tools/list result 必须是对象")
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise ValueError("tools/list result.tools 必须是列表")
        cursor = result.get("nextCursor")
        if cursor is not None and not isinstance(cursor, str):
            raise ValueError("tools/list nextCursor 必须是字符串或 null")
        return cls(tools, complete=cursor is None)

    def to_openai_tools(self) -> list[dict]:
        """MCP Tool → OpenAI function calling；名称不兼容时拒绝而非静默改写。"""
        exported = []
        for tool in self._tools:
            name = tool["name"]
            if not _OPENAI_TOOL_NAME.fullmatch(name):
                raise ValueError(f"MCP 工具名无法无损映射为 OpenAI function 名: {name}")
            exported.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.get("description", ""),
                    "parameters": copy.deepcopy(tool["inputSchema"]),
                },
            })
        return exported

    def to_mcp_tools(self) -> list[dict]:
        """导出完整 MCP Tool 描述，保留 inputSchema／annotations／未知扩展字段。"""
        return copy.deepcopy(list(self._tools))

    def intercept(self, call: Any) -> MCPCallDecision:
        """在执行前检查 tools/call 的 name 与 arguments；本方法没有任何副作用。"""
        if not isinstance(call, Mapping):
            return MCPCallDecision(False, "", ("tools/call 必须是对象",))
        name = call.get("name")
        if not isinstance(name, str) or not name:
            return MCPCallDecision(False, "", ("tools/call.name 必须是非空字符串",))
        if not self.complete:
            return MCPCallDecision(False, name, ("MCP 工具目录尚未完整加载",))
        tool = self._by_name.get(name)
        if tool is None:
            return MCPCallDecision(False, name, (f"工具未在 tools/list 目录中声明: {name}",))
        arguments = call.get("arguments", {})
        violations = validate_tool_arguments(name, arguments, tool["inputSchema"])
        return MCPCallDecision(not violations, name, tuple(violations))


def openai_tools_to_mcp(tools: Any) -> list[dict]:
    """OpenAI function calling → MCP Tool 列表，用于离线适配与契约对拍。"""
    if not isinstance(tools, list):
        raise ValueError("OpenAI tools 必须是列表")
    converted = []
    names: set[str] = set()
    folded: set[str] = set()
    for raw in tools:
        if not isinstance(raw, Mapping) or raw.get("type") != "function":
            raise ValueError("OpenAI tools 仅支持 type=function")
        function = raw.get("function")
        if not isinstance(function, Mapping):
            raise ValueError("OpenAI tool.function 必须是对象")
        name = _tool_name(function.get("name"))
        if not _OPENAI_TOOL_NAME.fullmatch(name):
            raise ValueError(f"OpenAI function 名不符合受控契约: {name}")
        if name in names or name.casefold() in folded:
            raise ValueError(f"OpenAI function 名重复或大小写冲突: {name}")
        names.add(name)
        folded.add(name.casefold())
        description = function.get("description", "")
        if not isinstance(description, str):
            raise ValueError(f"OpenAI function {name} 的 description 必须是字符串")
        parameters = function.get("parameters")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError(f"OpenAI function {name} 的 parameters 根节点必须是 object")
        converted.append({
            "name": name,
            "description": description,
            "inputSchema": copy.deepcopy(parameters),
        })
    return converted
