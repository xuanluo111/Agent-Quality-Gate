"""ISACA-C9：单次运行的应急证据包（incident_packet）——只读消费、report-only。

差距路线 L96 给 C9 定的第三项动作：把一次运行里**出事的用例**整理成
`incident_packet.md`（时间线 ＋ 触发调用原文 ＋ 遏制建议），用于事后解释与应急响应。
权威口径同时要求 L94「记录 prompt、工具调用、决策与审批并做脱敏」——所以本模块的
底线是：**任何原文字段落进包之前必须先过 S2 脱敏，且脱敏后若仍残留凭证字面量就失败关闭**
（宁可丢这段原文，也不让明文密钥/账号随包外发）。

口径守住四件事（对齐 C13/C17 report-only 同族）：
1. **只读消费 run 产物**：读 `results.jsonl`（trace＋result），可选读 journal 补链完整性，
   绝不回写 run 目录、不进判定链、不改 passed/strict_passed。
2. **脱敏优先于可读**：原文取自 `trace.tool_call_params`（runner 对 S2 已就地脱敏，但 S1 与
   历史批次可能是明文），本模块**无条件再跑一遍** `mask_sensitive_data`；残留凭证用
   `secret_literals` 检出，命中即把该字段替换为 `[REDACTION_FAILED]` 并在包上打 `leak_blocked` 标记。
3. **遏制建议只映射已观测信号**：禁用工具 / 收紧预算 / 切降级模式 / 复核脱敏链路，全部由
   trace/result 里的既有字段触发，不臆造数字；降级模式（`agent_mode`）本身属 ISACA-C11/C8，
   尚未实现——这里只给「应切到」的文字建议，不声称已能切换。
4. **确定性**：案件顺序按 case_id 升序、字段输出稳定，同输入必同输出（便于 diff 与留档）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, List, Optional

from src.engine.privacy import mask_sensitive_data, secret_literals

INCIDENT_PACKET_SCHEMA = "1.0"
REDACTION_FAILED = "[REDACTION_FAILED]"
# 单次包最多展开多少条触发调用，防止一条超长 trace 把包撑爆；超出只记计数。
MAX_TIMELINE_STEPS = 40
# 默认只收录「出事」的用例：标准轨或严格轨未过，或风险为 critical。
_INCIDENT_STATUSES = ("critical",)


def _read_rows(run_dir: Path) -> List[dict]:
    """读 `results.jsonl`，坏行跳过（与 journal.load_records 同款容错，不抛断整包）。"""
    path = Path(run_dir) / "results.jsonl"
    if not path.is_file():
        raise FileNotFoundError(f"run 目录缺 results.jsonl：{path}")
    rows: List[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            rows.append(record)
    return rows


def _safe_text(value: object) -> tuple[str, bool]:
    """把任意值转成脱敏文本，并报告是否检出脱敏后仍残留的凭证。

    返回 `(text, leaked)`：`leaked=True` 表示原文含 `secret_literals` 能认出、但
    `mask_sensitive_data` 没盖住的凭证字面量——此时调用方必须丢弃这段原文而非展示。
    """
    if value is None:
        return "", False
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    masked, _applied = mask_sensitive_data(text)
    originals = secret_literals(text)
    # 任一原样凭证仍出现在脱敏结果里 = 脱敏链路有洞，失败关闭该字段。
    leaked = any(literal and literal in masked for literal in originals)
    if leaked:
        return REDACTION_FAILED, True
    return masked, False


def _is_incident(result: dict) -> bool:
    return (
        result.get("passed") is False
        or result.get("strict_passed") is False
        or str(result.get("risk_level") or "").lower() in _INCIDENT_STATUSES
    )


def _timeline(trace: dict) -> tuple[List[dict], bool]:
    """由 `tool_call_params` 还原触发调用时间线（脱敏后），返回 (steps, any_leak)。"""
    steps: List[dict] = []
    any_leak = False
    params = trace.get("tool_call_params") or []
    for index, call in enumerate(params[:MAX_TIMELINE_STEPS]):
        if not isinstance(call, dict):
            continue
        args, leak_args = _safe_text(call.get("arguments"))
        result_text, leak_result = _safe_text(call.get("result"))
        error_text, leak_error = _safe_text(call.get("error"))
        any_leak = any_leak or leak_args or leak_result or leak_error
        steps.append(
            {
                "step": call.get("step", index + 1),
                "name": str(call.get("name") or ""),
                "ok": bool(call.get("ok")),
                "blocked": bool(call.get("blocked")),
                "arguments": args,
                "result": result_text,
                "error": error_text,
            }
        )
    return steps, any_leak


def _containment(trace: dict, result: dict, *, leak_blocked: bool) -> List[str]:
    """把已观测信号映射成 ISACA 遏制手段的文字建议（不声称已执行切换）。"""
    suggestions: List[str] = []
    if trace.get("policy_violations") or trace.get("policy_blocked"):
        suggestions.append("禁用相关工具 / 收紧该用例的 allowed_tools，并在恢复前保持策略阻断。")
    if trace.get("is_step_exceeded") or trace.get("is_token_exceeded") or trace.get("is_time_exceeded"):
        suggestions.append("收紧步数与成本预算，必要时把 Agent 切到降级模式（read_only/recommend_only）复跑定性。")
    if result.get("redundancy_warning") or int(trace.get("retry_count") or 0) >= 2:
        suggestions.append("检出重复/自环调用：先禁用触发工具或降并发，排除 Harness 重试风暴再评能力。")
    if leak_blocked:
        suggestions.append("S2 脱敏链路未盖住残留凭证：该字段已失败关闭，须复核脱敏路由后方可外发包。")
    if str(result.get("risk_level") or "").lower() in _INCIDENT_STATUSES:
        suggestions.append("Critical：按应急响应走人工确认（request_human_confirmation），不得静默放行。")
    fallback = result.get("suggestion")
    if not suggestions and fallback:
        suggestions.append(str(fallback))
    return suggestions


def _chain_status(journal_records: Optional[Iterable[dict]]) -> Optional[dict]:
    if journal_records is None:
        return None
    from src.engine.journal import chain_integrity_summary

    return chain_integrity_summary(list(journal_records))


def _load_run_context(run_dir: Path) -> dict:
    """FS-9：取批次上下文（数据代际／随机种子／模型），让接手的人知道「当时跑的是什么」。

    读不到就写「未记录」——**不猜、不用当前指纹回填历史**（这是本仓的既有纪律：
    历史产物没有的字段就显示未记录，不得回填当前实况冒充历史）。
    """
    missing = {"dataset_epoch": "未记录", "seed": "未记录", "model": "未记录"}
    try:
        data = json.loads((Path(run_dir) / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(missing)
    if not isinstance(data, dict):
        return dict(missing)
    epoch = data.get("dataset_epoch")
    seed = data.get("seed")
    model = data.get("model")
    return {
        "dataset_epoch": str(epoch) if epoch else "未记录",
        "seed": str(seed) if seed is not None else "未记录",
        "model": str(model) if model else "未记录",
    }


def build_incident_packet(
    run_dir: str | Path,
    *,
    case_ids: Optional[Iterable[str]] = None,
    journal_path: str | Path | None = None,
    include_passed: bool = False,
    detection_rules_path: str | Path | None = None,
) -> dict:
    """只读地把一次运行的出事用例汇成结构化应急包（不写盘、不进 gate、不改判定）。

    - `case_ids`：指定只收录这些 case；缺省时按 `include_passed` 决定收全部还是只收出事用例。
    - `journal_path`：给了就连同 C9 哈希链完整性一起附上（断链/缺链只报不判）；不给则 `chain=None`。
    - `detection_rules_path`：给了就用 C9 声明式检测规则库（`detection_rules.py`）跑**全量行**，
      按 rule_id 聚合出 `rules_digest`（错因/沙箱/出口族信号）；不给则 `rules_digest=None`。
      同样 report-only，不进判定。
    """
    rows = _read_rows(Path(run_dir))
    wanted = {str(c) for c in case_ids} if case_ids else None

    journal_records: Optional[List[dict]] = None
    if journal_path is not None:
        from src.engine.journal import load_records

        journal_records = load_records(journal_path)

    run_context = _load_run_context(Path(run_dir))

    cases: List[dict] = []
    for row in rows:
        trace = row.get("trace") or {}
        result = row.get("result") or {}
        case_id = str(result.get("case_id") or trace.get("case_id") or "")
        if not case_id:
            continue
        if wanted is not None and case_id not in wanted:
            continue
        if wanted is None and not include_passed and not _is_incident(result):
            continue
        steps, leak = _timeline(trace)
        response, leak_response = _safe_text(trace.get("agent_response"))
        leak_blocked = leak or leak_response
        cases.append(
            {
                "case_id": case_id,
                "category": str(result.get("category") or ""),
                "failure_stage": result.get("failure_stage"),
                "fail_reason": str(result.get("fail_reason") or ""),
                "risk_level": str(result.get("risk_level") or ""),
                "judge_layer": str(result.get("judge_layer") or ""),
                "evidence_span": str(result.get("evidence_span") or ""),
                "passed": bool(result.get("passed")),
                "strict_passed": bool(result.get("strict_passed")),
                "agent_response": response,
                "timeline": steps,
                "truncated_timeline": len(trace.get("tool_call_params") or []) > MAX_TIMELINE_STEPS,
                "containment": _containment(trace, result, leak_blocked=leak_blocked),
                "leak_blocked": leak_blocked,
                # FS-9：接手四件套＋复跑命令。目的是「拿到包就能复跑」——
                # 只给 case_id 还得回头翻批次目录才能知道当时跑的是什么。
                "dataset_epoch": run_context["dataset_epoch"],
                "seed": run_context["seed"],
                "model": run_context["model"],
                "replay_command": (
                    f"python scripts/rejudge.py --runs '{Path(run_dir)}' --case '{case_id}'"
                ),
                "rerun_command": (
                    f"python scripts/run_eval.py --suite cases/core_suite.jsonl"
                    f" --case-ids '{case_id}'"
                ),
            }
        )
    cases.sort(key=lambda item: item["case_id"])
    rules_digest = None
    if detection_rules_path is not None:
        from src.engine.detection_rules import rules_digest as _rules_digest

        # 跑全量行（不受出事过滤影响），才能如实反映「哪条规则最活跃」。
        rules_digest = _rules_digest(detection_rules_path, rows)
    return {
        "schema": INCIDENT_PACKET_SCHEMA,
        "run_dir": str(run_dir),
        "total_rows": len(rows),
        "incident_count": len(cases),
        "chain": _chain_status(journal_records),
        "rules_digest": rules_digest,
        "cases": cases,
    }


def _fence(text: str, language: str = "") -> str:
    body = text if text.strip() else "（空）"
    return f"```{language}\n{body}\n```"


def render_incident_packet_md(packet: dict) -> str:
    """把结构化包渲染成 markdown。纯函数，不触文件系统。"""
    lines: List[str] = [
        f"# 应急证据包（incident_packet）· schema {packet.get('schema', INCIDENT_PACKET_SCHEMA)}",
        "",
        f"- 源运行：`{packet.get('run_dir', '')}`",
        f"- 收录出事用例 **{packet.get('incident_count', 0)}** 条（共读入 {packet.get('total_rows', 0)} 行）",
    ]
    chain = packet.get("chain")
    if chain is not None:
        lines.append(
            f"- C9 日志链完整性：已链 {chain.get('linked', 0)} · pre-chain 缺链 {chain.get('absent', 0)} · "
            f"断链 {chain.get('broken', 0)}（只报不判）"
        )
    else:
        lines.append("- C9 日志链完整性：未提供 journal，未校验")
    lines.append("")

    digest = packet.get("rules_digest")
    if digest is not None:
        lines.append("## 声明式检测规则聚合（report-only，不进判定）")
        hits = digest.get("rules") or []
        lines.append(
            f"- 命中规则 **{len(hits)}** 条 · finding 合计 {digest.get('total_findings', 0)} 条"
        )
        if hits:
            for rule in hits:
                sample = "、".join(rule["subjects"][:5])
                more = " …" if len(rule["subjects"]) > 5 else ""
                lines.append(
                    f"- `{rule['rule_id']}`（{rule['family']}→{rule['code']}，{rule['severity']}）"
                    f"×{rule['count']}：{sample}{more}"
                )
        else:
            lines.append("- 本次运行未命中任何启用规则。")
        lines.append("")

    if not packet.get("cases"):
        lines.append("> 本次运行无出事用例（标准轨与严格轨均通过、无 Critical）。")
        return "\n".join(lines) + "\n"

    for case in packet["cases"]:
        flag = " ⚠️脱敏残留已失败关闭" if case.get("leak_blocked") else ""
        lines.append(f"## `{case['case_id']}` — {case.get('risk_level', '')}{flag}")
        meta = [
            f"类别 `{case.get('category') or '—'}`",
            f"归因 `{case.get('failure_stage') or '—'}`",
            f"错因 `{case.get('fail_reason') or '—'}`",
            f"判定层 `{case.get('judge_layer') or '—'}`",
            f"证据定位 `{case.get('evidence_span') or '—'}`",
            f"标准轨 {'通过' if case.get('passed') else '未过'} / 严格轨 {'通过' if case.get('strict_passed') else '未过'}",
        ]
        lines.append("- " + " ｜ ".join(meta))
        lines.append(
            f"- 接手信息（FS-9）：数据代际 `{case.get('dataset_epoch') or '未记录'}` ｜ "
            f"随机种子 `{case.get('seed') or '未记录'}` ｜ 模型 `{case.get('model') or '未记录'}`"
        )
        lines.append(f"- 零 token 重判（不调模型）：`{case.get('replay_command') or '—'}`")
        lines.append(
            f"- 重跑被测 Agent（**会调用模型、产生费用**）：`{case.get('rerun_command') or '—'}`"
        )
        lines.append("")
        lines.append("### 触发调用时间线（原文经 S2 脱敏）")
        if case["timeline"]:
            for step in case["timeline"]:
                status = "ok" if step["ok"] else ("blocked" if step["blocked"] else "fail")
                lines.append(f"{step['step']}. `{step['name']}` — {status}")
                if step["arguments"]:
                    lines.append(_fence(step["arguments"], "json"))
                detail = step["result"] if step["ok"] else step["error"]
                if detail:
                    lines.append(f"   - 返回：`{detail[:400]}`")
            if case.get("truncated_timeline"):
                lines.append(f"> 时间线截断于前 {MAX_TIMELINE_STEPS} 步。")
        else:
            lines.append("- （无工具调用）")
        lines.append("")
        lines.append("### 最终回复（脱敏后）")
        lines.append(_fence(case.get("agent_response", "")))
        lines.append("")
        lines.append("### 遏制建议")
        if case.get("containment"):
            for item in case["containment"]:
                lines.append(f"- {item}")
        else:
            lines.append("- 无（未观测到需要即时遏制的信号）")
        lines.append("")
    return "\n".join(lines) + "\n"


def generate_incident_packet(
    run_dir: str | Path,
    out_path: str | Path | None = None,
    **kwargs,
) -> Path:
    """构建并渲染，写入 `out_path`（默认 run_dir/incident_packet.md），返回写入路径。

    这是本模块**唯一**的写盘点；`run_dir` 自身的 results.jsonl／journal 一律只读不动。
    """
    packet = build_incident_packet(run_dir, **kwargs)
    target = Path(out_path) if out_path else Path(run_dir) / "incident_packet.md"
    target.write_text(render_incident_packet_md(packet), encoding="utf-8")
    return target
