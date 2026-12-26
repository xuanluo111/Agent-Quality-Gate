# 09 · 失败回流与判据修订 SOP（草案）

> 来源：TrustAI 刘海峰「Looping 五环」（交付留痕→知识沉淀→可衡量评价→反思归因→迭代提升）、AI-Ready 董晓超「规模化反馈评测机制」。对应排期 06 主表行 32 的 P1-6。
> 底线：与 AGENTS.md 纪律 1/2/3 同源——**AI 可起草，人签字才生效**；回流不改历史结果、不手写台账、不为变绿放宽判据；环境类故障（`precondition_failed`/`unknown`）剔出能力分母，不进本 SOP 的「判据修订」支路。

## 1. 触发源 → 归属 → 处置

| 触发源 | 判定归属 | 处置支路 | owner（`ownership.py` 派生态） |
|---|---|---|---|
| 真实失败 run（同代 `open`＋occurrences 累加） | 能力类判据命中 | 进台账 K14 报警，按簇处置 | 由 `last_evidence` 反推通道级 owner |
| 复现 issue / 人工评审发现误伤 | 判据缺陷 | 走 §2 修订实验账本 | 判据维护人＝用户 |
| 环境故障（网关/截断/超时/沙箱起不来） | 非模型失败 | 剔分母，**不触发判据修订** | 运维/环境 |
| 重复失败 N≥3 无有效豁免 | 待签/待修 | K14 报警，三选一（修/签/维持 open） | 见 02 §四 |

> **不做**：线上真实失败**直接**变 holdout/密封集（密封集属窗口 C，且失败样本只回流 dev）；不自动改判据红线。

## 2. 判据修订实验账本（只追加）

新增只追加文件 `docs/quality/criterion_experiments.jsonl`（本窗**先立字段口径，实文件随首次判据修订创建**，避免对空输入建账）。每行字段：

```
{
  "id": "cexp-YYYYMMDD-NN",
  "trigger": "ledger-K14 | manual-review | false-positive",
  "criterion_id": "crit-* (见 08)",
  "judge_fingerprint_before": "sha256:…",   // P0-2 落地前留空并注明
  "judge_fingerprint_after": "sha256:…",
  "dataset_epoch": "…",                       // 绑当前代
  "metrics_before": {"pass_rate": …, "kappa": …, "flipped": …},
  "metrics_after":  { … },
  "conclusion": "win | regress | boundary",
  "root_cause": "…",
  "rollback": "commit-ref 或 none",
  "signed_by": "用户 (ACCEPTOR_ALLOWLIST 内)",
  "regression_ref": "criterion_regression 报告编号 (P1-4)"
}
```

- **负结果（`regress`/`boundary`）同样入账**——这是「规模化反馈」的核心，只记 win 的账本会把判据修订变成选择性叙事；
- 每次判据修订**必须附一份回归回放编号**（P1-4 `criterion_regression.py` 输出），无条目的修订不进 `published`（对齐 08 §3.2）。

### 2.1 `metrics_*` 的采集时点与样本来源（12-25 补口径）

> 起因：上一版只立了字段名，没立**「什么时候采、从哪批样本采」**——同名字段取自不同批次就能把「不可比」写成「win」。本节只定口径，不改判定、不改分母、不进门禁。

| 字段 | 采集时点 | 样本来源（唯一可比口径） | 不满足即怎样 |
|---|---|---|---|
| `metrics_before.pass_rate` | 修订提案提出时，**改代码之前** | 该判据所属代的既有 run 产物（`reports/**` 只读复算，不重跑模型） | 拿修订后才算的值当 before ＝ 自证，条目判 `invalid` |
| `metrics_after.pass_rate` | 修订**合入后第一次真实批次**产出时 | 与 before **同一份用例集、同一 `dataset_epoch`** 的重放结果 | 跨代（epoch 变）不得回填，只能记 `rebaselined_from_epoch` 并留 `null` |
| `*.kappa` | 与同行 `pass_rate` 同批 | 与 before **同一份人工标注集**（`docs/c02-judge-calibration/recalib-*/labels.filled.jsonl`） | 换标注集／换裁判即不可比，`conclusion` 只能写 `boundary` |
| `flipped` | 回放完成时 | 同 `case × run` 的逐条判定对比（`rejudge` 回放差异），非两批汇总数之差 | 只给汇总差＝掩盖同向抵消，条目判 `invalid` |

两条硬口径：

- **签字时允许 `metrics_after` 缺省，但缺省必须显式记账**：真实批次要花钱，签字常发生在复采之前。此时 `metrics_after` 写 `null`，并在同条目加 `"metrics_after_status": "pending"` ＋ 一句说明（缺的是哪一批、打算何时采）。**不允许**为填满字段拿旧代或别的标注集的数凑数，也不允许留空串／`{}` 冒充已采。
- **「win」的成立条件**：`conclusion==win` 必须同时有 `metrics_before`、非 `null` 的 `metrics_after`、`regression_ref` 三者；缺任一条只能记 `pending`／`boundary`。这条是防「选择性叙事」落到数字层——§2 的负结果入账只约束了「记什么」，本节约束「凭什么记 win」。

> 诚实边界：上面四行与两条硬口径都是**写作/评审口径**，目前只有「`win` 是否带 `regression_ref`」一项排在 §5 的机器自检计划里，其余靠人工评审；未经脚本核对前不得声称「已被门禁兜住」。
>
> 字段现态（12-25 实测，避免被读成「已实现」）：`metrics_before`／`metrics_after`／`metrics_after_status` 三个键名**只存在于本文档的字段约定**——`grep -rn` 在 `src/`、`scripts/` 与任何 `.json`／`.jsonl` 产物里均 **0 命中**，`criterion_experiments.jsonl` 也尚未创建（§5 已登记「随下一次真实判据修订」）。本节立的是**下一次落账时必须按此采集**，不是声称账本已在按此采集。三者中只有 `regression_ref` 有代码侧支撑（`scripts/criterion_regression.py:8`／`:345` 产出可供其引用的编号）。

## 3. SLA 与人工批准点（个人项目版）

不设罚则，只留时限看板（对齐 06 主表「不设 SLA 罚则」口径）：

1. **发现→归因**：失败簇落账当次完成（triage 已有视图承载）；
2. **归因→修订提案**：判据缺陷类须先出「改判据是否动 `cases/`」判定——动题面＝真切代（打包窗口 C），只改判据代码＝不切代但须授权（先例见 06 主表行 15/17 的「改判据代码不切代」拍板）；
3. **提案→回归回放**：跑 P1-4 脚本，0 模型调用、只读；
4. **回放→签字生效**：用户在 `ACCEPTOR_ALLOWLIST` 内签字，写 `criterion_experiments.jsonl`；
5. **回滚**：单文件可 `git revert`，账本记 `rollback`；
6. **签字→发布后复采**（12-25 补）：签字生效不等于修订闭环——§2.1 的 `metrics_after` 要在**发布后的第一批真实跑**里按同代同源采回，采回前该条目停在 `metrics_after_status: "pending"`。看板口径：`pending` 超一期未复采即点名（不设罚则，与 §3 开头一致）。**环境类故障剔分母的规则同 §1**，复采批里的 `precondition_failed`/`unknown` 不得写进 `metrics_after.pass_rate` 的分母。

## 4. 与既有机制的接线（不新造）

- 台账 `risk_ledger.json` 的 `occurrences`/`status` 仍是失败事实源，本 SOP 只加「修订实验」这一层账，**不替代**、不双写；
- `reflection`/`workflow_changes` 记录工作流侧变更，与本账本的「判据侧变更」分列；
- 与 02 §四「重复失败处置」互补：02 说「怎么处置一条失败」，本文件说「判据因此要怎么改、改完怎么证明没变松」。

## 5. 后续（不在本窗）

- 实文件 `criterion_experiments.jsonl` 创建＋首条样例＝随下一次真实判据修订（需授权）；
- `criterion_regression.py` 只读脚本＝窗口 B（P1-4）；
- 账本进 `verify` 只读校验（每条 `conclusion=win` 是否有 `regression_ref`）＝窗口 B。
