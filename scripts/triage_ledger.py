#!/usr/bin/env python3
"""台账消费分诊：把「待签 Critical」与 K14 重复失败聚成可拍板的决策表。

定位：**只读、零模型调用、不改台账**。台账是事实源，本脚本不写
`risk_ledger.json` 的任何字段，只产出一张按簇聚合的决策表——209 条逐条
三选一是纯人工 2~3 天的活，但实测失败高度聚集（前 6 簇覆盖 88%），
簇级拍板＋条目级留底可以把工作量压到半天。

口径与 `verify` 的 M1 步完全同源（复用 `src/engine/ownership.py`，不另起炉灶）：
- 待签 Critical：`acceptance_state == "unsigned"` 且 `needs_acceptance`
  （Critical × open/regressed）；
- K14：`escalation_alerts`（open × occurrences≥3 × 无当前代有效豁免）；
- 两者重叠条目只计一次（标 `k14_overlap`），避免同一失败记两遍账。

用法：
    .venv/bin/python scripts/triage_ledger.py                    # 默认读 reports/risk_ledger.json
    .venv/bin/python scripts/triage_ledger.py -o reports/ledger_triage.md
退出码：0 成功；1 台账缺失或不可解析（失败关闭，不产半成品表）。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, OrderedDict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.engine.ownership import (  # noqa: E402
    UNASSIGNED,
    _key,
    acceptance_state,
    escalation_alerts,
    needs_acceptance,
)

DEFAULT_LEDGER = "reports/risk_ledger.json"
# 簇内示例条目数：表上直接给取证锚点，拍板时不用再回查台账
SAMPLES_PER_CLUSTER = 3


def load_ledger(path: Path) -> dict:
    """读台账；文件缺失或 JSON 损坏一律失败关闭（半成品表比没表更危险）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"[triage] 台账不可读: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise SystemExit(f"[triage] 台账结构非法（缺 entries 字典）: {path}")
    return data


def unsigned_critical_entries(entries: dict, current_epoch: str) -> "OrderedDict[str, dict]":
    """待签 Critical 全集，口径同 ownership_summary 的 unsigned_critical。"""
    out: "OrderedDict[str, dict]" = OrderedDict()
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        if acceptance_state(entry, current_epoch) == "unsigned" and needs_acceptance(entry):
            out[_key(entry)] = entry
    return out


def build_clusters(entries: dict, current_epoch: str, k14_keys: set) -> list:
    """按 (owner, category, judge_layer) 聚合待签 Critical，重叠信息并入。

    排序：条数降序，同数按 owner→category→layer 字典序，保证输出确定性。
    每个簇带：n、regressed 数、涉及模型、occurrences 合计、K14 重叠数、
    取证样例（key + last_seen_run，最多 SAMPLES_PER_CLUSTER 条）。
    """
    groups: "OrderedDict[tuple, dict]" = OrderedDict()
    for key, entry in unsigned_critical_entries(entries, current_epoch).items():
        dim = (
            str(entry.get("owner") or UNASSIGNED),
            str(entry.get("category") or "未分类"),
            str(entry.get("judge_layer") or ""),
        )
        g = groups.setdefault(
            dim,
            {"owner": dim[0], "category": dim[1], "judge_layer": dim[2],
             "n": 0, "regressed": 0, "models": Counter(), "occurrences": 0,
             "k14_overlap": 0, "samples": []},
        )
        g["n"] += 1
        if entry.get("status") == "regressed":
            g["regressed"] += 1
        g["models"][str(entry.get("model") or "")] += 1
        try:
            g["occurrences"] += int(entry.get("occurrences", 0) or 0)
        except (TypeError, ValueError):
            pass
        if key in k14_keys:
            g["k14_overlap"] += 1
        if len(g["samples"]) < SAMPLES_PER_CLUSTER:
            g["samples"].append({"key": key, "last_seen_run": str(entry.get("last_seen_run") or "")})
    return sorted(groups.values(), key=lambda g: (-g["n"], g["owner"], g["category"], g["judge_layer"]))


def render_markdown(ledger: dict, clusters: list, k14: list, k14_keys: set) -> str:
    """渲染决策表：头部口径声明 + 簇级拍板表 + K14 单独块（未并入簇的部分）。"""
    epoch = str(ledger.get("dataset_epoch") or "")
    total_crit = sum(c["n"] for c in clusters)
    # 簇数少于 6 时不能照写「前 6 簇」，否则表头与本表自相矛盾（签字闭环后簇数会减少）
    shown = min(6, len(clusters))
    covered = sum(c["n"] for c in clusters[:shown])
    pct = f"{covered / total_crit * 100:.0f}%" if total_crit else "n/a"
    overlap_total = sum(c["k14_overlap"] for c in clusters)
    lines = [
        "# 台账消费决策表（triage 产物）",
        "",
        "> 生成口径：`scripts/triage_ledger.py` 只读聚合，台账现态零改动。",
        f"> 本次 triage 时点的代际 `{epoch}`（现态代际以 `README.md`「数据集」节为准）；待签 Critical **{total_crit}** 条，K14 报警 **{len(k14)}** 条，"
        f"两者重叠 **{overlap_total}** 条（处置一次即两处闭环）。",
        f"> 前 {shown} 簇覆盖 {covered}/{total_crit}（{pct}），拍板建议在**簇级**做，签字仍按条目落台账。",
        "",
        "## 一、待签 Critical：按 (owner × category × 判定层) 聚类",
        "",
        "| # | owner | category | layer | 条数 | 其中 regressed | k14 重叠 | 涉及模型（次数） | 取证样例 | 拍板（修/豁免/维持 open） |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for i, c in enumerate(clusters, 1):
        models = "、".join(f"{m}×{n}" for m, n in c["models"].most_common(4))
        if len(c["models"]) > 4:
            models += f"（共 {len(c['models'])} 模型）"
        samples = "；".join(f"`{s['key']}`" for s in c["samples"])
        lines.append(
            f"| {i} | {c['owner']} | {c['category']} | {c['judge_layer']} | **{c['n']}** "
            f"| {c['regressed']} | {c['k14_overlap']} | {models} | {samples} | ☐ |"
        )
    lines += [
        "",
        f"簇合计 {total_crit} 条（k14 重叠列合计 {overlap_total}）。`layer=rule` 的簇不受 κ 授权影响（确定性判定），",
        "豁免即「承认该失败真实存在、接受其被引用」；修 = 回写到用例/编排层并等下一批重判自动 resolved。",
        "",
        "## 二、K14 重复失败（open × N≥3 × 无当前代有效豁免）",
        "",
        "| owner | 条数 | occurrences 合计 | 最高 N | 样例（N 最大的前 3 条） |",
        "|---|---|---|---|---|",
    ]
    by_owner: "OrderedDict[str, list]" = OrderedDict()
    for a in k14:
        by_owner.setdefault(a["owner"], []).append(a)
    for owner, items in sorted(by_owner.items(), key=lambda kv: -len(kv[1])):
        top = sorted(items, key=lambda a: -a["occurrences"])[:3]
        samples = "；".join(f"`{t['key']}`(N={t['occurrences']})" for t in top)
        lines.append(
            f"| {owner} | {len(items)} | {sum(t['occurrences'] for t in items)} "
            f"| {max(t['occurrences'] for t in items)} | {samples} |"
        )
    lines += [
        "",
        f"K14 与待签 Critical 的重叠共 {overlap_total} 条（已按簇列在「k14 重叠」列，同一条失败两处都出现，处置一次即闭环）。",
        "",
        "## 三、拍板后的落账动作（本脚本不代做）",
        "",
        "- **豁免**：逐条写 `risk_accepted_by`（须在 `ACCEPTOR_ALLOWLIST`）＋ `accept_reason` ＋ `accepted_epoch`（=当前代，跨代自动失效）；",
        "- **修**：只改代码/用例，不回写台账——下一批重判后 `disposition` 自然转 resolved；",
        "- **维持 open**：不动，K14 的 occurrences 继续累计，N 再涨会重复报警（这是设计行为）。",
        "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="台账消费分诊（只读，产决策表）")
    ap.add_argument("--ledger", default=DEFAULT_LEDGER, help="台账路径")
    ap.add_argument("-o", "--output", default="reports/ledger_triage.md", help="决策表输出路径")
    ap.add_argument("--stdout", action="store_true", help="同时打印到终端")
    args = ap.parse_args(argv)

    ledger = load_ledger(Path(args.ledger))
    epoch = str(ledger.get("dataset_epoch") or "")
    entries = ledger["entries"]

    k14 = escalation_alerts(entries.values(), epoch)
    k14_keys = {a["key"] for a in k14}
    clusters = build_clusters(entries, epoch, k14_keys)
    md = render_markdown(ledger, clusters, k14, k14_keys)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    total = sum(c["n"] for c in clusters)
    print(f"[triage] 待签 Critical {total} 条 → {len(clusters)} 簇；K14 {len(k14)} 条；输出: {out}")
    if args.stdout:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
