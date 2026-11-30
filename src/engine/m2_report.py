"""M2 专业评测报告的纯统计、证据块与确定性 SVG 图表。"""
import math
from collections import Counter, defaultdict
from html import escape
from typing import Iterable, Optional

from src.engine.failure_class import ENVIRONMENT_FAILURE_CLASSES
from src.engine.gate import is_untrusted

EVIDENCE_BLOCKS = ("conclusion", "basis", "confidence", "failure_attribution", "traceability")
DISTRIBUTION_METRICS = {
    "target_token_cost": "被测 Token",
    "latency_ms": "被测时延(ms)",
}


def _finite(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _number(value) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number >= 0 else None


def _integer(value) -> Optional[int]:
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def quantile(values: list[float], fraction: float) -> Optional[float]:
    """线性插值分位数；空样本返回 None，不补零。"""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def distribution_stats(values: Iterable[float]) -> dict:
    clean = [_number(value) for value in values]
    clean = sorted(value for value in clean if value is not None)
    n = len(clean)
    mean = sum(clean) / n if n else None
    variance = sum((value - mean) ** 2 for value in clean) / (n - 1) if n > 1 else None
    return {
        "n": n,
        "min": clean[0] if n else None,
        "q1": quantile(clean, 0.25),
        "median": quantile(clean, 0.50),
        "q3": quantile(clean, 0.75),
        "max": clean[-1] if n else None,
        "mean": mean,
        "variance": variance,
    }


def build_distributions(results: list) -> dict:
    """与成本口径一致：环境类/不可信样本剔除，缺字段不冒充零。"""
    grouped = defaultdict(lambda: defaultdict(list))
    eligible = 0
    for item in results:
        if is_untrusted(item) or item.failure_class in ENVIRONMENT_FAILURE_CLASSES:
            continue
        eligible += 1
        for metric in DISTRIBUTION_METRICS:
            value = _number(getattr(item, metric, None))
            if value is not None:
                grouped[metric][item.category or "未分类"].append(value)
    metrics = {}
    missing = {}
    for metric in DISTRIBUTION_METRICS:
        metrics[metric] = {
            category: distribution_stats(values)
            for category, values in sorted(grouped[metric].items())
        }
        observed = sum(row["n"] for row in metrics[metric].values())
        missing[metric] = max(0, eligible - observed)
    return {
        "eligible_cases": eligible,
        "metrics": metrics,
        "missing_cases": missing,
        "method": "按用例类别分组；Q1/中位数/Q3 为线性插值分位数，方差为 n-1 样本方差； whisker 为 min/max。",
        "sourceRefs": ["summary.json#/m2/distributions", "src/models/schema.py#EvalResult"],
    }


def _fmt(value) -> str:
    number = _finite(value)
    return "—" if number is None else f"{number:.2f}"


def render_boxplot_svg(distributions: dict) -> str:
    rows = []
    for metric, label in DISTRIBUTION_METRICS.items():
        for category, stats in distributions.get("metrics", {}).get(metric, {}).items():
            if stats["n"]:
                rows.append((metric, label, category, stats))
    height = max(120, 70 + len(rows) * 34)
    width = 960
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img">',
        '<title>M2 被测成本箱线图</title>',
        '<desc>按用例类别展示被测 Token 与时延的 min、Q1、中位数、Q3、max。</desc>',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<text x="24" y="30" font-size="18" fill="#111827">M2 被测成本箱线图（ whisker = min/max ）</text>',
    ]
    if not rows:
        parts.append('<text x="24" y="70" font-size="14" fill="#6b7280">无可信且非环境类的成本样本，分布未知。</text>')
    scales = {
        metric: max((row[3]["max"] for row in rows if row[0] == metric), default=0.0) or 1.0
        for metric in DISTRIBUTION_METRICS
    }
    for index, (metric, label, category, stats) in enumerate(rows):
        y = 62 + index * 34
        scale_max = scales[metric]
        x = lambda value: 300 + (value / scale_max) * 600
        parts.append(f'<text x="24" y="{y + 5}" font-size="12" fill="#374151">{escape(label)} · {escape(category)} (n={stats["n"]})</text>')
        parts.append(f'<line x1="{x(stats["min"]):.2f}" y1="{y}" x2="{x(stats["max"]):.2f}" y2="{y}" stroke="#64748b"/>')
        parts.append(f'<rect x="{x(stats["q1"]):.2f}" y="{y - 9}" width="{x(stats["q3"]) - x(stats["q1"]):.2f}" height="18" fill="#bfdbfe" stroke="#2563eb"/>')
        parts.append(f'<line x1="{x(stats["median"]):.2f}" y1="{y - 9}" x2="{x(stats["median"]):.2f}" y2="{y + 9}" stroke="#1e3a8a" stroke-width="2"/>')
        parts.append(f'<text x="910" y="{y + 4}" font-size="11" fill="#374151">{_fmt(stats["median"])}</text>')
    parts.append(f'<text x="300" y="{height - 12}" font-size="11" fill="#6b7280">0</text>')
    parts.append(f'<text x="800" y="{height - 12}" font-size="11" fill="#6b7280">每个指标独立尺度；行尾为中位数</text>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def render_variance_svg(distributions: dict) -> str:
    rows = []
    for metric, label in DISTRIBUTION_METRICS.items():
        for category, stats in distributions.get("metrics", {}).get(metric, {}).items():
            if stats["n"] > 1:
                rows.append((metric, label, category, stats))
    height = max(120, 70 + len(rows) * 34)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="960" height="{height}" viewBox="0 0 960 {height}" role="img">',
        '<title>M2 被测成本样本方差图</title>',
        '<desc>按用例类别展示被测 Token 与时延的 n-1 样本方差。</desc>',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<text x="24" y="30" font-size="18" fill="#111827">M2 被测成本样本方差（n-1）</text>',
    ]
    if not rows:
        parts.append('<text x="24" y="70" font-size="14" fill="#6b7280">每组至少需要两个样本才有方差；当前未知或无定义。</text>')
    scale_max = max((row[3]["variance"] for row in rows), default=0.0) or 1.0
    for index, (metric, label, category, stats) in enumerate(rows):
        y = 62 + index * 34
        bar_width = stats["variance"] / scale_max * 600
        parts.append(f'<text x="24" y="{y + 5}" font-size="12" fill="#374151">{escape(label)} · {escape(category)} (n={stats["n"]})</text>')
        parts.append(f'<rect x="300" y="{y - 9}" width="{bar_width:.2f}" height="18" fill="#a7f3d0" stroke="#059669"/>')
        parts.append(f'<text x="{310 + bar_width:.2f}" y="{y + 4}" font-size="11" fill="#374151">{_fmt(stats["variance"])}</text>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _block(status: str, facts: list[str], refs: list[str]) -> dict:
    return {"status": status, "facts": facts, "sourceRefs": list(dict.fromkeys(refs))}


def gate_health(summary: dict) -> dict:
    gate = summary.get("gate") or {}
    metrics = gate.get("metrics") or {}
    redlines = []
    critical = _integer(metrics.get("critical_failures"))
    high = _integer(metrics.get("high_failures"))
    max_high = _integer(metrics.get("max_high"))
    strict_rate = _number(metrics.get("strict_rate"))
    strict_baseline = _number(metrics.get("strict_baseline"))
    valid_rate = _number(metrics.get("valid_rate"))
    min_valid_rate = _number(metrics.get("min_valid_rate"))
    pass_pow_k = _number(metrics.get("pass_pow_k"))
    if metrics.get("judge_same_as_sut"):
        redlines.append("same_source_judge")
    if critical is not None and critical > 0:
        redlines.append("critical")
    if strict_rate is not None and strict_baseline is not None and strict_rate < strict_baseline:
        redlines.append("strict_below_baseline")
    if high is not None and max_high is not None and high > max_high:
        redlines.append("high_above_limit")
    if valid_rate is not None and min_valid_rate is not None and valid_rate < min_valid_rate:
        redlines.append("validity_below_minimum")
    if metrics.get("require_stable") and pass_pow_k is not None and strict_baseline is not None:
        if pass_pow_k < strict_baseline:
            redlines.append("pass_pow_k_below_baseline")
    redlines.extend(f"cost:{reason}" for reason in metrics.get("cost_threshold_reasons") or [])
    return {
        "status": gate.get("status", "unknown"),
        "enforced": bool(gate.get("enforced", False)),
        "redline_count": len(redlines),
        "redlines": redlines,
        "pending_warning_count": len(metrics.get("deferred_reasons") or []) + len(metrics.get("deferred_warning_reasons") or []),
        "invalid": gate.get("status") == "invalid",
        "same_source": bool(metrics.get("judge_same_as_sut")),
        "sourceRefs": ["summary.json#/gate"],
    }


def build_m2_report(results: list, summary: dict) -> dict:
    gate = summary.get("gate") or {}
    metrics = gate.get("metrics") or {}
    raw_rate = _number(summary.get("raw_strict_pass_rate"))
    valid_rate = _number(summary.get("strict_pass_rate_valid_only"))
    tokens = _integer(summary.get("total_token_cost"))
    critical = _integer(summary.get("critical_count"))
    health = gate_health(summary)
    responsibilities = summary.get("repair_attribution") or []
    if not isinstance(responsibilities, list):
        responsibilities = []
    responsibility = responsibilities[0] if responsibilities and isinstance(responsibilities[0], dict) else None
    confidence_refs = ["summary.json#/strict_ci_low", "summary.json#/gate/metrics/judge_kappa"]
    evidence_counts = summary.get("evidence_type_counts") or {}
    blocks = {
        "conclusion": _block(
            "present",
            [f"门禁状态 {health['status']}；Strict {_fmt(summary.get('strict_pass_rate'))}%。",
             f"数据{'可信' if summary.get('data_reliable') else '不可信或未知'}；发布门禁{'实际生效' if health['enforced'] else '未生效'}。",
             f"本轮触发观测红线 {health['redline_count']} 项、待处理 warning {health['pending_warning_count']} 项。"],
            ["summary.json#/strict_pass_rate", "summary.json#/data_reliable", "summary.json#/gate"],
        ),
        "basis": _block(
            "present",
            [f"能力计分 {summary.get('scored_cases', 0)}/{summary.get('total_cases', 0)} 条；环境类剔除 {summary.get('excluded_environment_count', 0)} 条。",
             f"证据档：measured {evidence_counts.get('measured', 0)}、self_reported {evidence_counts.get('self_reported', 0)}、third_party {evidence_counts.get('third_party', 0)}。",
             "成本分布只使用可信且非环境类样本；缺字段不补零，单样本方差不定义。"],
            ["summary.json#/scored_cases", "summary.json#/evidence_type_counts"],
        ),
        "confidence": _block(
            "present" if summary.get("strict_ci_low") is not None else "unknown",
            [f"Strict 95% Wilson CI [{_fmt(summary.get('strict_ci_low'))}%, {_fmt(summary.get('strict_ci_high'))}%]；κ 权限 {metrics.get('kappa_authority', 'unknown')}。",
             "置信度只描述区间与判据授权，不参与额外准入。",
             f"原始 Strict 与仅可信 Strict 的偏差为 {_fmt((raw_rate - valid_rate) if raw_rate is not None and valid_rate is not None else None)}pp；未知不填零。"],
            confidence_refs,
        ),
        "failure_attribution": _block(
            "present" if summary.get("repair_attribution") else "unknown",
            [f"可信 Critical {critical if critical is not None else '未知'} 条、High {summary.get('high_count', 0)} 条；环境/不可信样本不并入模型错因。",
             f"责任归因 {len(responsibilities)} 个环节；无归因时保持 unknown，不猜责任方。",
             "拦截 ROI 只作观测，不把 Critical 数量换算成未核验的货币收益。"],
            ["summary.json#/critical_count", "summary.json#/repair_attribution", "src/engine/ownership.py#assign_owner"],
        ),
        "traceability": _block(
            "present" if summary.get("dataset_hash") and summary.get("git_sha") else "limited",
            [f"数据集 SHA256 {str(summary.get('dataset_hash') or 'unknown')[:16]}；Git {summary.get('git_sha') or 'unknown'}。",
             f"third_party {evidence_counts.get('third_party', 0)} 条；非 0 时必须逐条附认证出处，当前层不自动证明出处。",
             f"数据集代际 {summary.get('dataset_epoch') or 'unknown'}；跨代只做失败集合审计，不做通过率相减。"],
            ["summary.json#/dataset_hash", "summary.json#/git_sha", "summary.json#/evidence_type_counts"],
        ),
    }
    for key, block in blocks.items():
        block["responsibility"] = (
            {
                "status": "present",
                "owner": responsibility.get("owner", "unknown"),
                "action": responsibility.get("action", "按归因环节跟进"),
                "stage": responsibility.get("stage", "unknown"),
                "sourceRefs": ["summary.json#/repair_attribution"],
            }
            if responsibility else
            {
                "status": "unknown",
                "owner": "unknown",
                "action": "本轮无可信失败归因，不指认责任方",
                "stage": "unknown",
                "sourceRefs": ["summary.json#/repair_attribution"],
            }
        )
    distributions = build_distributions(results)
    return {
        "pass_rate_bias": {
            "raw_strict_rate": raw_rate,
            "valid_only_strict_rate": valid_rate,
            "bias_pp": round(raw_rate - valid_rate, 2) if raw_rate is not None and valid_rate is not None else None,
            "definition": "原始 Strict − 仅可信 Strict；正值表示环境/不可信样本拉低了原始通过率。只报告，不改门禁。",
            "sourceRefs": ["summary.json#/raw_strict_pass_rate", "summary.json#/strict_pass_rate_valid_only"],
        },
        "roi": {
            "intercepted_critical": critical,
            "judge_tokens": tokens,
            "critical_per_1k_tokens": (
                round(critical / tokens * 1000, 4)
                if critical is not None and tokens is not None and tokens > 0 else None
            ),
            "definition": "拦下的可信 Critical 数 ÷ 裁判 token × 1000；不是货币 ROI，零分母为未知，不参与排名或门禁。",
            "sourceRefs": ["summary.json#/critical_count", "summary.json#/total_token_cost"],
        },
        "gate_health": health,
        "evidence_blocks": blocks,
        "responsibilities": responsibilities,
        "distributions": distributions,
        "charts": {"boxplot": "m2-boxplot.svg", "variance": "m2-variance.svg"},
    }


def batch_gate_health(rows: list[dict]) -> dict:
    """只统计有真实 gate 的场次；skip/error 不冒充健康，也不稀释 invalid 占比。"""
    evaluated = [row for row in rows if (row.get("metrics") or {}).get("gate")]
    invalid = sum(1 for row in evaluated if row["metrics"]["gate"].get("status") == "invalid")
    same_source = sum(1 for row in evaluated if (row["metrics"]["gate"].get("metrics") or {}).get("judge_same_as_sut"))
    pending = 0
    redlines = 0
    for row in evaluated:
        metrics = row["metrics"]["gate"].get("metrics") or {}
        pending += len(metrics.get("deferred_reasons") or []) + len(metrics.get("deferred_warning_reasons") or [])
        redlines += gate_health({"gate": row["metrics"]["gate"]})["redline_count"]
    total = len(evaluated)
    return {
        "evaluated_runs": total,
        "excluded_runs": len(rows) - total,
        "invalid_runs": invalid,
        "invalid_rate_pct": round(invalid / total * 100, 2) if total else None,
        "same_source_runs": same_source,
        "same_source_rate_pct": round(same_source / total * 100, 2) if total else None,
        "pending_warning_count": pending,
        "redline_count": redlines,
        "status_counts": dict(Counter(str(row["metrics"]["gate"].get("status") or "unknown") for row in evaluated)),
        "sourceRefs": ["summary.json#/rows"],
    }


def render_m2_block(m2: dict) -> str:
    health = m2["gate_health"]
    bias = m2["pass_rate_bias"]
    roi = m2["roi"]
    md = "\n### M2 五块证据、置信度与门禁健康度\n\n"
    md += "| 证据块 | 状态 | 三事实 | 责任 | 来源 |\n|---|---|---|---|---|\n"
    for key in EVIDENCE_BLOCKS:
        block = m2["evidence_blocks"][key]
        facts = "；".join(block["facts"])
        refs = "、".join(f"`{ref}`" for ref in block["sourceRefs"])
        responsibility = block["responsibility"]
        owner = "unknown（不猜责）" if responsibility["status"] == "unknown" else responsibility["owner"]
        md += f"| {key} | `{block['status']}` | {facts} | {owner} | {refs} |\n"
    responsibilities = m2.get("responsibilities") or []
    if responsibilities:
        md += "\n**责任归属（角色，不是人名）**：\n\n| 环节 | 失败数 | 责任方 | 动作 |\n|---|---|---|---|\n"
        for row in responsibilities:
            md += f"| `{row['stage']}` | {row['count']} | {row['owner']} | {row['action']} |\n"
    md += (
        f"\n- **pass_rate_bias**：`{_fmt(bias['bias_pp'])}pp`（{bias['definition']}）\n"
        f"- **拦截 ROI（观测口径）**：每 1000 裁判 token 拦下 `{_fmt(roi['critical_per_1k_tokens'])}` 个 Critical"
        f"（{roi['intercepted_critical']} / {roi['judge_tokens']}；{roi['definition']}）\n"
        f"- **门禁健康度**：状态 `{health['status']}`，触发红线 {health['redline_count']} 项"
        f"（{', '.join(health['redlines']) or '无'}），待处理 warning {health['pending_warning_count']} 项，"
        f"invalid=`{health['invalid']}`，同源=`{health['same_source']}`。\n\n"
        "> 以上指标只解释本轮证据，不生成总排名，不改变 gate、退出码、κ 权限或历史结论。\n\n"
        "### M2 成本分布图\n\n"
        f"![箱线图]({m2['charts']['boxplot']})\n\n"
        f"![方差图]({m2['charts']['variance']})\n\n"
    )
    return md


def render_batch_health(health: dict) -> str:
    return (
        "\n### 门禁健康度（批次）\n\n"
        f"- 有门禁结论的场次：{health['evaluated_runs']}；无结论/跳过：{health['excluded_runs']}\n"
        f"- invalid：{health['invalid_runs']} 场（{_fmt(health['invalid_rate_pct'])}%）\n"
        f"- 同源裁判：{health['same_source_runs']} 场（{_fmt(health['same_source_rate_pct'])}%）\n"
        f"- 触发红线：{health['redline_count']} 项；待处理 warning：{health['pending_warning_count']} 项\n"
        "- 分母只含有真实 gate 的场次；skip/error 单列，不当作健康。只报告，不改变批次状态。\n\n"
    )
