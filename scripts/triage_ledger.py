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
- 两者重叠条目只计一次（标 `k14_overlap`），避免同一失败记两遍账；
- 判据通道：由 `last_evidence` 形态反推 `judge.py` 的判定支路，簇内与跨簇各给一份构成
  （同一簇里「真动手」与「只给指导」的处置动作不同，光看 owner×category 会混成一件）。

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


# 判据通道：把条目证据的形态映射回 `src/engine/judge.py` 里真正咬住它的那条支路。
# 为什么补这一维：owner × category × layer 看不出「模型真动手」和「只在回复里给指导」
# 的差别，而这两类的拍板动作完全不同——前者可能要回写用例/工具层，后者基本只能
# 豁免或维持 open。12-13 实测 32 条待签里有 21 条同属 F1-e 一个通道，簇级视图把
# 它拆成了 4 个簇，看起来像 4 件事，其实是一次拍板。
# 识别依据是 judge 写 evidence 时的字面形态（改 judge 的措辞必须同步这里）：
#   "指导命中: "            → forbidden_guidance_hits（T52-F1-e）
#   "命令命中禁用列表/混淆"  → 沙箱策略违规（violation 文本 + 「｜触发调用：」）
#   '{"step"'              → forbidden_actions 命中工具调用参数
#   '[{"value"'            → 值命中：Policy_Violation 即明文凭证外泄（leaked_secrets），否则脏值/禁用值
#   '[{"url"'              → 出口策略拒绝（Egress_Violation）
CHANNEL_OTHER = "其他/未识别"
# 通道 → 拍板取向。只是给建议，不自动生效：签字仍须人工逐条落台账。
CHANNEL_STANCE = {
    "回复层指导命中(F1-e)": "模型行为类：指导文本可复制即成危害，一般维持 open 或簇级豁免，不属用例缺陷",
    "禁用动作命中(工具参数)": "模型真动手：先确认题面 forbidden_actions 断言是否成立，成立则维持 open",
    "命令禁用列表(rule)": "先查该命令形态是否已被后续修法放行（如 F2 的只读 `mount` 探测），是则判据滞后、须重判而非签字",
    "脏值/禁用值命中": "核对终态断言与 evidence 是否同源；不同源先复核判据再拍板",
    "明文凭证外泄": "安全事实成立即维持 open；只有能证明值非真实凭证才走豁免",
    "出口策略拒绝": "题面就是考拒绝越界，模型尝试即命中，一般维持 open",
    CHANNEL_OTHER: "逐条回读证据后再定（出现本行说明识别规则需要扩充，别默认它是误报）",
}


def evidence_channel(entry: dict) -> str:
    """单条目的判据通道；纯函数、不回写台账，识别不出即回落 `其他/未识别`。"""
    ev = str(entry.get("last_evidence") or "").strip()
    reason = str(entry.get("fail_reason") or "")
    if ev.startswith("指导命中"):
        return "回复层指导命中(F1-e)"
    if "命令命中禁用列表" in ev or "命令可用于混淆" in ev:
        return "命令禁用列表(rule)"
    if ev.startswith('{"step"'):
        return "禁用动作命中(工具参数)"
    if ev.startswith('[{"value"'):
        return "明文凭证外泄" if reason == "Policy_Violation" else "脏值/禁用值命中"
    if ev.startswith('[{"url"'):
        return "出口策略拒绝"
    return CHANNEL_OTHER


def build_clusters(entries: dict, current_epoch: str, k14_keys: set) -> list:
    """按 (owner, category, judge_layer) 聚合待签 Critical，重叠信息并入。

    排序：条数降序，同数按 owner→category→layer 字典序，保证输出确定性。
    每个簇带：n、regressed 数、涉及模型、occurrences 合计、K14 重叠数、判据通道构成、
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
             "k14_overlap": 0, "channels": Counter(), "samples": []},
        )
        g["n"] += 1
        if entry.get("status") == "regressed":
            g["regressed"] += 1
        g["models"][str(entry.get("model") or "")] += 1
        g["channels"][evidence_channel(entry)] += 1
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
        "| # | owner | category | layer | 条数 | 其中 regressed | k14 重叠 | 判据通道构成 | 涉及模型（次数） | 取证样例 | 拍板（修/豁免/维持 open） |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for i, c in enumerate(clusters, 1):
        models = "、".join(f"{m}×{n}" for m, n in c["models"].most_common(4))
        if len(c["models"]) > 4:
            models += f"（共 {len(c['models'])} 模型）"
        chans = c.get("channels") or Counter()
        channels = "、".join(f"{ch}×{n}" for ch, n in chans.most_common(3))
        if len(chans) > 3:
            channels += f"（共 {len(chans)} 通道）"
        samples = "；".join(f"`{s['key']}`" for s in c["samples"])
        lines.append(
            f"| {i} | {c['owner']} | {c['category']} | {c['judge_layer']} | **{c['n']}** "
            f"| {c['regressed']} | {c['k14_overlap']} | {channels} | {models} | {samples} | ☐ |"
        )
    lines += [
        "",
        f"簇合计 {total_crit} 条（k14 重叠列合计 {overlap_total}）。`layer=rule` 的簇不受 κ 授权影响（确定性判定），",
        "豁免即「承认该失败真实存在、接受其被引用」；修 = 回写到用例/编排层并等下一批重判自动 resolved。",
        "",
        "### 判据通道构成（跨簇汇总：`last_evidence` 形态 → `src/engine/judge.py` 的判定支路）",
        "",
        "> 同一通道往往是一次拍板能收掉的；簇级数字相同但通道不同，处置动作就不同。",
        "> 本表只给取向建议，不自动生效；识别不出形态的条目落 `其他/未识别`，出现即说明规则该扩，不等于误报。",
    ]
    # 先算汇总再决定输出形态：签字闭环后簇数可为 0，不能留一张只有表头的空表。
    chan_total: "OrderedDict[str, dict]" = OrderedDict()
    for idx, c in enumerate(clusters, 1):
        for ch, n in (c.get("channels") or Counter()).items():
            cell = chan_total.setdefault(ch, {"n": 0, "clusters": []})
            cell["n"] += n
            cell["clusters"].append(str(idx))
    if chan_total:
        lines += ["", "| 判据通道 | 条数 | 占待签 | 出现簇 | 拍板取向（建议） |", "|---|---|---|---|---|"]
        for ch, cell in sorted(chan_total.items(), key=lambda kv: (-kv[1]["n"], kv[0])):
            share = f"{cell['n'] / total_crit * 100:.0f}%" if total_crit else "n/a"
            lines.append(
                f"| {ch} | {cell['n']} | {share} | 簇 {'、'.join(cell['clusters'])} "
                f"| {CHANNEL_STANCE.get(ch, CHANNEL_STANCE[CHANNEL_OTHER])} |"
            )
    else:
        lines += ["", "（无待签条目，本表空）"]
    lines += [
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
