"""N4：结构化授权链（谁授权／授予什么／其下调用几次）的只读统计与展示。

授权链只来自**外部 Agent 轨迹显式上报**（T31 轨迹重放）。自有沙箱的人工确认
只挂起、从不自动批准（tools.py:153），没有真实批准人可记——所以端点跑批里这个
容器恒为空，AQG 也不该凭空补一个「批准人」出来。

这里只搬运外部系统**已经上报**的事实：不推断批准人、不重判 HITL、不进门禁。
与 HITL 处置口径不一致时如实并列呈现，不据此判负——那是消费，属窗口 C。
"""

from __future__ import annotations

from typing import Sequence

from src.models.schema import EvalResult


def _is_replay_result(result: EvalResult) -> bool:
    """结果层 model 带 `trace:` 前缀时的**补充**信号。

    它不是可靠信号：真实管线里结果上的 model 会被 `config.model` 覆盖
    （run_eval.py:170 `result.model = model`），`trace:<slug>` 只活在 trace 上，
    到不了结果层。所以「是不是重放批次」以批次级 `agent_trace` 为准，
    本函数只兜手工构造的结果。
    """
    return str(result.model or "").startswith("trace:")


def authorization_metrics(results: Sequence[EvalResult], *, replay_batch: bool = False) -> dict:
    """构造只读报告数据；不剔除样本，也不把授权记录换算成成功率或合规率。

    `replay_batch` 是**批次级**信号（run_meta.agent_trace 非空即本批来自外部轨迹重放）。
    只看结果层会把重放批次误判成端点跑批，「未上报」的披露就整块消失——
    那等于把「外部没提供」默默读成「什么都没发生」。
    """
    cases = []
    replay_cases = 0
    for result in sorted(results, key=lambda item: item.case_id):
        if replay_batch or _is_replay_result(result):
            replay_cases += 1
        if not result.authorization_chain:
            continue
        cases.append(
            {
                "case_id": result.case_id,
                "hitl_mode": result.hitl_mode or "",
                "grants": [item.model_dump(mode="json") for item in result.authorization_chain],
            }
        )
    return {
        "total_cases": len(results),
        "observed_cases": len(cases),
        "unobserved_cases": len(results) - len(cases),
        "replay_cases": replay_cases,
        "grants": sum(len(row["grants"]) for row in cases),
        "cases": cases,
    }


def _markdown_cell(value: object) -> str:
    """外部文本只进展示，不得借竖线或换行篡改报告表格结构。"""
    return str(value).replace("|", "&#124;").replace("\r", " ").replace("\n", "<br>")


def render_authorization_block(metrics: dict) -> str:
    """N4 报告块：展示外部上报的授权链，并说清它不改变任何判定。"""
    observed = int(metrics.get("observed_cases") or 0)
    replay_cases = int(metrics.get("replay_cases") or 0)
    if not observed and not replay_cases:
        # 端点跑批没有「批准人」这个概念，整块不渲染——避免制造「好像漏了」的错觉。
        return ""
    md = "\n### 结构化授权链（N4，仅观测）\n\n"
    md += (
        "> 授权链只来自**外部 Agent 轨迹显式上报**。自有沙箱的人工确认只挂起、从不自动批准，"
        "没有真实批准人可记，所以端点跑批没有这一项——AQG 不推断批准人、不重判 HITL。"
        "**不改变 gate、退出码、排名或 κ 权限**；与 HITL 处置口径不一致时如实并列，不据此判负。\n\n"
    )
    md += (
        f"- **用例**：共 `{int(metrics.get('total_cases') or 0)}` 条，"
        f"已上报 `{observed}` 条，未上报 `{int(metrics.get('unobserved_cases') or 0)}` 条\n"
        f"- **来源**：轨迹重放批次 `{replay_cases}` 条（授权链只可能来自重放批次）\n"
        f"- **授权记录**：`{int(metrics.get('grants') or 0)}` 条\n\n"
    )
    rows = metrics.get("cases") or []
    if not rows:
        md += (
            "> 本轮外部轨迹未上报任何授权链。**「未上报」表示外部没有提供，"
            "不表示没有发生授权**——不得据此推断「无人审批」。\n"
        )
        return md
    md += (
        "| 用例 | 尝试 | 授权方 | 授予范围 | 其下调用次数 | 记录时间 | HITL 处置 |\n"
        "|------|------|--------|----------|--------------|----------|-----------|\n"
    )
    for row in rows:
        for grant in row["grants"]:
            calls = grant.get("calls")
            md += (
                f"| `{_markdown_cell(row['case_id'])}` | {_markdown_cell(grant.get('attempt', 0))} | "
                f"{_markdown_cell(grant.get('actor', ''))} | {_markdown_cell(grant.get('scope', ''))} | "
                f"{calls if calls is not None else '未提供'} | "
                f"{_markdown_cell(grant.get('decided_at') or '未提供')} | "
                f"{_markdown_cell(row.get('hitl_mode') or '未判定')} |\n"
            )
    return md + "\n"
