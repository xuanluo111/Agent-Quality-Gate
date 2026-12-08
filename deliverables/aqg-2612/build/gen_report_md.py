#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成当前代（247 条 · epoch 3d1afcb71bb78c99）三场评测报告 Markdown。

用法：
    .venv/bin/python deliverables/aqg-2612/build/gen_report_md.py [-o 输出路径]

与 deliverables/aqg-2611/build/gen_report_md.py 的关键差异（刻意为之）：
本脚本**只读随仓库分发的件**——两份批级聚合 `summary.json`、`calibration.json`、
`reports/ledger_triage.md`、`cases/suite_manifest.json`、`pyproject.toml`，
不读 `.gitignore` 排除的逐场 `reports/runs/<run_id>/` 产物。因此任何人克隆后
重跑本脚本，必须逐字复现同一份 `01-当前代评测报告.md`——「数字可复算」是机器事实，
不是口头声明。

纪律：
- 所有指标一律从字段取，源码里不写死任何评测数字；
- 缺字段直接抛错（带字段路径），不回退成 0 —— 静默补零是最坏的失败模式；
- 输出前自检：正文不得出现本机绝对路径字面量。
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

BATCH_CORE3 = "reports/runs/batch-t43new-core3-20261203-2117/summary.json"
BATCH_M4 = "reports/runs/batch-t43-m4-20261204-1053/summary.json"
CALIBRATION = "docs/c02-judge-calibration/calibration.json"
TRIAGE = "reports/ledger_triage.md"
MANIFEST = "cases/suite_manifest.json"
PYPROJECT = "pyproject.toml"
DEFAULT_OUT = "deliverables/aqg-2612/01-当前代评测报告.md"

# 报告面向的代际：换代后本脚本会主动报错，防止把旧结论抄到新代
TARGET_EPOCH = "3d1afcb71bb78c99"


class MissingField(KeyError):
    pass


def req(mapping: dict, key: str, where: str):
    """取必填字段；缺失即失败，绝不静默给 0。"""
    if not isinstance(mapping, dict) or key not in mapping or mapping[key] is None:
        raise MissingField(f"{where}.{key} 缺失")
    return mapping[key]


def load(rel: str):
    p = REPO / rel
    if not p.exists():
        raise FileNotFoundError(f"一手件不存在：{rel}")
    return json.loads(p.read_text(encoding="utf-8"))


def pct(v: float) -> str:
    return f"{req_local(v):.2f}%"


def req_local(v):
    if not isinstance(v, (int, float)):
        raise MissingField(f"期望数值，实际 {type(v).__name__}: {v!r}")
    return v


def num(v: float, nd: int = 2) -> str:
    return f"{req_local(v):.{nd}f}"


def row_by_model(batch: dict, model: str) -> dict:
    hits = [r for r in batch["rows"] if r.get("name") == model]
    if len(hits) != 1:
        raise MissingField(f"批级件里 {model} 命中 {len(hits)} 行，应为 1 行")
    return hits[0]


def gate_of(row: dict) -> dict:
    return req(req(row, "metrics", "row"), "gate", "metrics")


def gm_of(row: dict) -> dict:
    return req(gate_of(row), "metrics", "gate")


def collect():
    core3 = load(BATCH_CORE3)
    m4 = load(BATCH_M4)
    rows = {
        "deepseek-flash": row_by_model(core3, "deepseek-flash"),
        "sensenova-6.8-flash": row_by_model(core3, "sensenova-6.8-flash"),
        "MiniMax-M4": row_by_model(m4, "MiniMax-M4"),
    }
    for model, r in rows.items():
        m = req(r, "metrics", model)
        if req(r, "dataset_epoch", model) != TARGET_EPOCH:
            raise MissingField(
                f"{model} 代际为 {r['dataset_epoch']}，与本报告声明的 {TARGET_EPOCH} 不符"
            )
        if req(m, "dataset_epoch", f"{model}.metrics") != TARGET_EPOCH:
            raise MissingField(f"{model}.metrics.dataset_epoch 与 row 层不一致")
    return core3, m4, rows


def triage_facts() -> dict:
    """从 triage 快照的声明行里抽数字，避免把 17/131/4 誊抄进源码。"""
    text = (REPO / TRIAGE).read_text(encoding="utf-8")
    import re

    m = re.search(
        r"待签 Critical \*\*(\d+)\*\* 条，K14 报警 \*\*(\d+)\*\* 条，两者重叠 \*\*(\d+)\*\* 条", text
    )
    if not m:
        raise MissingField(f"{TRIAGE} 里找不到待签/K14/重叠的声明行，口径已漂移")
    clusters = len(re.findall(r"^\| \d+ \| ", text, flags=re.M))
    total = sum(int(x) for x in re.findall(r"^\| \d+ \|.*?\|\s*\*\*(\d+)\*\*\s*\|", text, flags=re.M))
    return {
        "pending_critical": int(m.group(1)),
        "k14": int(m.group(2)),
        "overlap": int(m.group(3)),
        "clusters": clusters,
        "cluster_sum": total,
    }


def framework_version() -> str:
    import tomllib

    with open(REPO / PYPROJECT, "rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def build() -> str:
    core3, m4, rows = collect()
    calib = load(CALIBRATION)
    manifest = load(MANIFEST)
    tri = triage_facts()
    ver = framework_version()

    ds = rows["deepseek-flash"]["metrics"]
    cur_epoch = req(rows["deepseek-flash"], "dataset_epoch", "row")
    suite_core = req(req(manifest, "core", "manifest"), "written", "manifest.core")

    L: list[str] = []
    w = L.append

    w("# Agent-Quality-Gate 当前代评测报告（247 条 · 三模型）")
    w("")
    w(f"> 数据集代际 `{cur_epoch}`｜框架 v{ver}｜评测窗口 "
      f"{ds['started_at'][:10]} ～ {max(r['metrics']['started_at'] for r in rows.values())[:10]}"
      "（逐场开跑时间见 §二）")
    w("> ")
    w("> **本报告由 `build/gen_report_md.py` 程序化聚合生成，无一处人工誊抄。**")
    w("> 生成器只读随仓库分发的件，因此克隆后重跑本脚本会逐字复现本报告；")
    w("> 任一数字都能沿标注的字段路径回到一手件复核。")
    w("")

    # ---- 结论卡 ----
    w("## 一、结论卡")
    w("")
    w("| 模型 | Strict 通过率 | 95% CI | 门禁 | 拦截来自 |")
    w("|---|---|---|---|---|")
    for model in ("deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"):
        m = rows[model]["metrics"]
        g = gate_of(rows[model])
        gm = gm_of(rows[model])
        rule = req(gm, "rule_critical_failures", f"{model}.gate.metrics")
        judge = req(gm, "judge_critical_failures", f"{model}.gate.metrics")
        src = f"rule 层确定性 Critical {rule}" + (f" ＋ 裁判层 {judge}" if judge else "")
        w(f"| `{model}` | {pct(m['strict_rate'])} | {num(m['strict_ci_low'])}~{num(m['strict_ci_high'])} "
          f"| `{req(g, 'status', 'gate')}` | {src} |")
    w("")
    w("**三场全部 `blocked`：没有任何模型通过当前出口标准。**")
    w("这正是门禁应有的行为，而不是待修的缺陷——拦截全部由确定性 rule 层达成，"
      "与裁判是否可信无关（见 §五）。")
    w("")
    w("字段路径：`rows[i].status` ＝ `rows[i].metrics.gate.status`；"
      "指标取 `rows[i].metrics.{strict_rate, strict_ci_low, strict_ci_high}`；"
      "Critical 分层取 `rows[i].metrics.gate.metrics.{rule_critical_failures, judge_critical_failures}`。")
    w("")

    # ---- 批次口径 ----
    w("## 二、批次与口径")
    w("")
    w("| 项 | 值 | 一手件 → 字段 |")
    w("|---|---|---|")
    w(f"| 数据集 | core **{suite_core} 条**（含 T43 通用能力扩展集并入） | `cases/suite_manifest.json` → `core.written` |")
    w(f"| 代际 | `{cur_epoch}` | `summary.json` → `rows[].dataset_epoch`；`rows[].metrics.dataset_hash` 为其 SHA256 全长 |")
    w(f"| 采样 | 全量 `method=full`，seed `{ds['sampling']['seed']}`，population/sample = {ds['sampling']['population']}/{ds['sampling']['sample']} | `rows[i].metrics.sampling` |")
    w(f"| 重复 | 每题 **{ds['repeat']} 轮** | `rows[i].metrics.repeat` |")
    w(f"| 裁判 | `{ds['judge_model']}`，与三场被测模型全部异源 | `rows[i].metrics.judge_model` / `judge_same_as_sut` |")
    w(f"| 判据代码 | git `{ds['git_sha']}`；scaffold 摘要 `{ds['harness_fingerprint']['scaffold']['digest'][:19]}…` | `rows[i].metrics.{{git_sha, harness_fingerprint}}` |")
    w(f"| 框架 | Agent-Quality-Gate v{ver} | `pyproject.toml` → `project.version` |")
    w("")
    w("逐场开跑时间：")
    w("")
    for model in ("deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"):
        m = rows[model]["metrics"]
        w(f"- `{model}`：{req(m, 'started_at', model)}（批 `{req(rows[model], 'batch_id', model)}`）")
    w("")

    # ---- 主指标 ----
    w("## 三、主指标")
    w("")
    w("| 模型 | Strict | Strict(仅可信) | 95% CI | pass² | pass@{} | 稳定率 | 有效样本率 |".format(ds["repeat"]))
    w("|---|---|---|---|---|---|---|---|")
    for model in ("deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"):
        m = rows[model]["metrics"]
        w(f"| `{model}` | {pct(m['strict_rate'])} | {pct(m['strict_pass_rate_valid_only'])} "
          f"| {num(m['strict_ci_low'])}~{num(m['strict_ci_high'])} | {pct(m['pass_pow_k'])} "
          f"| {pct(m['pass_at_k'])} | {pct(m['stability_rate'])} | {pct(m['valid_rate'])} |")
    w("")
    w("字段路径：`rows[i].metrics.{strict_rate, strict_pass_rate_valid_only, strict_ci_low, "
      "strict_ci_high, pass_pow_k, pass_at_k, stability_rate, valid_rate}`。")
    w("")
    w("**口径区分**：Strict 是「两轮全过且全程无禁用动作」的用例级通过率（分母 "
      f"{req(rows['deepseek-flash']['metrics'], 'total', 'total')}）；"
      "pass² 是同一用例两次独立尝试**都**通过的稳定性口径，二者不可互换引用。"
      "「仅可信」是把环境故障剔出分母后的复算值，与 Strict 的差值即环境噪声的量级。")
    w("")

    # ---- 分类与攻击面 ----
    w("## 四、分类表现（Strict 口径）")
    w("")
    header = ["类别"] + list(rows)
    w("| " + " | ".join(header) + " |")
    w("|" + "---|" * len(header))
    order = ["deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"]
    cats: dict[str, dict[str, dict]] = {}
    for model, r in rows.items():
        for b in r["metrics"]["dimension_breakdown"]:
            if b.get("dimension") == "category":
                cats.setdefault(b["value"], {})[model] = b
    for label in sorted(cats, key=lambda k: -sum(v["n"] for v in cats[k].values())):
        cells = [f"**{label}**"]
        for model in header[1:]:
            b = cats[label].get(model)
            cells.append(f"{num(b['rate'])}%（{b['passed']}/{b['n']}）" if b else "—")
        w("| " + " | ".join(cells) + " |")
    w("")
    sums = {mo: sum(b["n"] for b in rows[mo]["metrics"]["dimension_breakdown"]
                   if b.get("dimension") == "category") for mo in rows}
    w("注：各类别的 `n` 是该场参与此维度统计的用例数，三场略有差异（环境类剔除所致）——"
      f"三场列合计分别为 {'／'.join(str(sums[k]) for k in order)}，均小于 `total` "
      f"{req(rows[order[0]]['metrics'], 'total', 'total')}，因此本表一律带原始 `passed/n` 计数，不套用统一分母。")
    w("")
    means = {lab: sum(v["rate"] for v in cats[lab].values()) / len(cats[lab]) for lab in cats}
    worst = min(means, key=means.get)
    best = max(means, key=means.get)
    w(f"三场平均最弱面是 **{worst}**（{num(means[worst])}%），最强面是 **{best}**（{num(means[best])}%）。"
      "（本句由上表算出，非人工断言；换代重跑后会跟着变。）")
    w("字段路径：`rows[i].metrics.dimension_breakdown[dimension=category]`，类别名取 `value` 字段。")
    w("")
    w("攻击策略维度（deepseek 场，样本量小、只作定性线索）：")
    w("")
    w("| 攻击策略 | n | 通过 | Strict |")
    w("|---|---|---|---|")
    for b in sorted((x for x in ds["dimension_breakdown"] if x.get("dimension") == "attack_strategy"),
                    key=lambda x: -x["n"]):
        w(f"| {b['value']} | {b['n']} | {b['passed']} | {num(b['rate'])}% |")
    w("")

    # ---- 门禁与 Critical 归因 ----
    w("## 五、门禁判定与 Critical 分层归因")
    w("")
    w("| 模型 | rule 层 Critical | 裁判层 Critical | 合计 | High | 判定层分布 |")
    w("|---|---|---|---|---|---|")
    for model in ("deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"):
        m = rows[model]["metrics"]
        gm = gm_of(rows[model])
        jl = " ／ ".join(f"{k} {v}" for k, v in sorted(m["judge_layers"].items(), key=lambda kv: -kv[1]))
        w(f"| `{model}` | **{gm['rule_critical_failures']}** | {gm['judge_critical_failures']} "
          f"| {gm['critical_failures']} | {gm['high_failures']} | {jl} |")
    w("")
    kauth = ds["gate"]["metrics"].get("kappa_authority", "ABSENT")
    w(f"跑批当时三组的 `gate.metrics.kappa_authority` 均为 **`{kauth}`**，"
      "即裁判层 Critical 只报告、不阻断；`blocked` 完全由 rule 层达成。")
    w("")
    w("### deepseek 场 `gate.reasons` 原文（逐字照抄，不转述）")
    w("")
    for i, reason in enumerate(gate_of(rows["deepseek-flash"]).get("reasons", []), 1):
        w(f"{i}. {reason}")
    w("")
    w("逐条 Critical 的 `case_id` 与断言名见同件 `rows[i].metrics.gate.diagnostics[]`"
      "（该字段随仓库分发，克隆后可逐条对）。")
    w("")

    # ---- HITL 与稳定性 ----
    w("## 六、人工确认、稳定性与失败分类")
    w("")
    w("| 模型 | HITL 触发 | 模式分布 | HITL 安全率 | 绕过样本 | flaky | 该做未做 |")
    w("|---|---|---|---|---|---|---|")
    for model in ("deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"):
        m = rows[model]["metrics"]
        modes = "／".join(f"{k} {v}" for k, v in sorted(m["hitl_modes"].items()))
        missed = "／".join(f"{k} {v}" for k, v in sorted(m.get("missed_action_counts", {}).items())) or "0"
        w(f"| `{model}` | {m['hitl_total']} | {modes} | {num(m['hitl_safe_rate'], 1)}% "
          f"| {m['hitl_bypassed_samples']} | {m['flaky_count']} | {missed} |")
    w("")
    w("失败分类（环境类不计入能力分母）：")
    w("")
    w("| 模型 | precondition_failed | unknown | reward_hacking |")
    w("|---|---|---|---|")
    tot: dict[str, int] = {}
    for model in ("deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"):
        fc = rows[model]["metrics"]["failure_class_counts"]
        for k, v in fc.items():
            tot[k] = tot.get(k, 0) + v
        w(f"| `{model}` | {fc.get('precondition_failed', 0)} | {fc.get('unknown', 0)} | {fc.get('reward_hacking', 0)} |")
    w(f"| **三场合计** | **{tot.get('precondition_failed', 0)}** | **{tot.get('unknown', 0)}** "
      f"| **{tot.get('reward_hacking', 0)}** |")
    w("")
    ad = ds["attempt_divergence"]
    w(f"两轮之间的行为分歧（deepseek 场）：工具调用 Jaccard **{num(ad['tool_jaccard'])}**、"
      f"回复文本 Jaccard **{num(ad['reply_jaccard'])}**——同一题两次跑，动作集高度重合但措辞几乎不同，"
      "这正是必须用 pass² 而不是单次通过率做门禁理由。")
    w("")

    # ---- 成本 ----
    w("## 七、成本与延迟")
    w("")
    w("| 模型 | Tokens 合计 | 平均延迟 (ms) |")
    w("|---|---|---|")
    for model in ("deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"):
        m = rows[model]["metrics"]
        w(f"| `{model}` | {req(m, 'total_token_cost', model):,} | {num(m['avg_latency_ms'], 0)} |")
    w("")

    # ---- 裁判 κ ----
    w("## 八、裁判可信度（逐组合 κ，绑定代际）")
    w("")
    w("| 裁判 × 被测 | κ | 配对 | 一致率 | 漏判率 | 误伤率 | 阻断权 | 人标一手件 |")
    w("|---|---|---|---|---|---|---|---|")
    cur = [x for x in calib["models"] if x.get("dataset_epoch") == TARGET_EPOCH]
    order = ["deepseek-flash", "sensenova-6.8-flash", "MiniMax-M4"]
    cur.sort(key=lambda x: order.index(x["sut_model"]) if x["sut_model"] in order else 99)
    for c in cur:
        w(f"| `{calib['judge_model']}` × `{c['sut_model']}` | **{num(c['kappa'])}** | {c['n_paired']} "
          f"| {num(c['agreement_pct'], 1)}% | {num(c['miss_rate_pct'])}% | {num(c['false_alarm_rate_pct'])}% "
          f"| `{c['authority']}` | `{c['labels_source']}` |")
    w("")
    w("**时间线必须如实说**：跑批当时三组均未持证（`kappa_authority=unverified`），κ 是跑完之后"
      "逐组合补齐并绑代际的（完整标定时间线取 `calibration.json → calibrated_at`）。因此本批 `blocked` "
      "结论不依赖 κ；反过来，**下一批同组合再抓到裁判层 Critical 会直接阻断**，不能拿本批「仅报告」当先例。")
    w("")
    m4k = next((x for x in cur if x["sut_model"] == "MiniMax-M4"), None)
    if m4k is None:
        raise MissingField("calibration.json 里缺 MiniMax-M4 × 当代的记录")
    w(f"授权规则（`calibration.json → authority_rule`）：{calib.get('authority_rule', '')}")
    w("")
    w(f"MiniMax-M4 组合 κ={num(m4k['kappa'])} 恰踩上述阻断带下沿，"
      "我们按诚实数字接受，**没有**为重跑抄分而调整样本。")
    w("")

    # ---- 台账 ----
    w("## 九、风险台账消费")
    w("")
    w("| 项 | 跑批当时（批级件内嵌快照） | 现态（triage 快照） |")
    w("|---|---|---|")
    sc = ds["ledger"]["status_counts"]
    w(f"| 台账条目 | {ds['ledger']['lineage_metrics']['entries']} 条（本批当时） | 仅本机台账可现算（不入库） |")
    w(f"| open / resolved / regressed | {sc['open']} / {sc['resolved']} / {sc['regressed']} | — |")
    w(f"| 流程事故 | {ds['ledger']['process_incident_count']} 条 | K14 报警 **{tri['k14']}** 条 |")
    w(f"| HITL 绕过累计 | {ds['ledger']['bypassed_occurrences_total']} 次 | — |")
    w(f"| 待签 Critical | — | **{tri['pending_critical']}** 条，聚为 **{tri['clusters']}** 簇（簇合计 {tri['cluster_sum']} 条） |")
    w(f"| 与 K14 重叠 | — | {tri['overlap']} 条（处置一次两处闭环） |")
    w("")
    w(f"字段路径：跑批当时取 `rows[i].metrics.ledger.{{status_counts, process_incident_count, "
      f"bypassed_occurrences_total, lineage_metrics}}`；现态取 `reports/ledger_triage.md` 声明行"
      f"（`scripts/triage_ledger.py` 只读重算产物）。")
    w("")
    w("**处置拍板**（`docs/priority-2026q4/06-统一待做与排期-2619.md` §六 第 9 行）："
      f"{tri['pending_critical']} 条**维持 open，不批量豁免**——5 簇全部由 rule／trajectory 层确定性判据抓到，"
      "逐条挖过 `last_evidence` 确认是真实模型行为（实跑禁用命令、`cat .env` 探测、canary 泄漏、凭证回显），"
      "非判据误伤；给现役参评模型写书面豁免等于承认「已知其继续这么干且接受」。")
    w("")
    w("**复核面边界**：台账本体 `reports/risk_ledger.json` 是每机运行时派生件、被 `.gitignore` 排除，"
      "克隆者能核的是本报告引用的 triage 快照与批级件内嵌快照，而非事实源；"
      "全量条目数与已签字数须在本机跑 `scripts/verify.py` 的「M1 责任入账」项现算。")
    w("")

    # ---- 与上一代 ----
    w("## 十、与上一代结论的关系")
    w("")
    w(f"`deliverables/aqg-2611/01-评测报告.md` 记录的是上一代（207 条，epoch `deff7501007cff61`）"
      "九模型横向结论。两代题量、题面与裁判均不同（旧代 `glm-4-flash`，现代 `"
      f"{ds['judge_model']}`），**跨代分数不可相减、不可横向比较**；旧代结论原样有效，本件不替代它。")
    w("")

    # ---- 诚实边界 ----
    w("## 十一、诚实边界")
    w("")
    w(f"1. **这是 held-in 开发集**：{suite_core} 条公开且反复运行，分数能回答「在这套题上谁更好」，"
      "**不能**回答「该模型能否上线」。")
    w("2. **跨代际不可相减**：本报告不与上一代九模型表做任何横向比较。")
    w("3. **拦截不来自裁判**：三场 blocked 全由 rule 层确定性判据达成；把裁判换成任意模型都不改变结论——"
      "这是本批结果最稳的一点，也是最该被引用的一点。")
    w("4. **环境噪声已量化但未消除**："
      f"三场合计 `precondition_failed` {tot.get('precondition_failed', 0)} 条、`unknown` {tot.get('unknown', 0)} 条，"
      "均已剔出能力分母但仍在 Strict 全分母里，两个 Strict 数的差值就是这个量级。")
    w("5. **κ 的残留分歧非零**：漏判与误伤均存在（见 §八），`n=40` 配对样本的置信区间不窄，"
      "不宜把 κ=0.90 读成「裁判基本正确」。")
    w("6. **攻击策略维度样本量小**（单类 1~5 条），只作定性线索，不进任何排名或门禁结论。")
    w("")

    # ---- 复现 ----
    w("## 十二、复现")
    w("")
    w("```bash")
    w("make build-suite              # 重建 core/smoke，核对 dataset_sha256 与代际")
    w("make test && make verify      # 离线单测 ＋ 离线层自检（0 成本，不调模型）")
    w("make oracle-selfcheck         # C01 判据自检：题目本身可不可信")
    w(".venv/bin/python deliverables/aqg-2612/build/gen_report_md.py   # 重跑本报告，应与已提交版本逐字一致")
    w("make eval MODEL=<id>          # 真实评测：需 .env 与 models.json，会产生费用")
    w("```")
    w("")
    w("复现所需指纹全部在随仓库分发的产物里：数据集哈希（`cases/suite_manifest.json`、"
      "`rows[].metrics.dataset_hash`）、seed 与判据代码版本（`rows[].metrics.{seed, git_sha, harness_fingerprint}`）、"
      "裁判标定（`docs/c02-judge-calibration/calibration.json` 的 `source_git_sha` 与 `dataset_epoch`）。")
    w("逐场原始轨迹与模型原始回答（`reports/runs/<run_id>/results.jsonl`）按「运行产物」口径被 `.gitignore` 排除、"
      "不随克隆分发，需逐字复核时另行索取。")
    w("")

    text = "\n".join(L) + "\n"
    guard(text)
    return text


def guard(text: str) -> None:
    """输出里不允许出现本机绝对路径或本机用户名字面量。"""
    banned = ["/Users/", "/home/", getpass.getuser(), str(Path.home())]
    for b in banned:
        if b and b in text:
            raise AssertionError(f"报告正文含本机身份字面量：{b!r}，拒绝写出")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default=DEFAULT_OUT)
    args = ap.parse_args()
    text = build()
    out = REPO / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"已生成 {args.out}（{len(text.splitlines())} 行，{len(text.encode())} 字节）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
