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

## 3. SLA 与人工批准点（个人项目版）

不设罚则，只留时限看板（对齐 06 主表「不设 SLA 罚则」口径）：

1. **发现→归因**：失败簇落账当次完成（triage 已有视图承载）；
2. **归因→修订提案**：判据缺陷类须先出「改判据是否动 `cases/`」判定——动题面＝真切代（打包窗口 C），只改判据代码＝不切代但须授权（先例见 06 主表行 15/17 的「改判据代码不切代」拍板）；
3. **提案→回归回放**：跑 P1-4 脚本，0 模型调用、只读；
4. **回放→签字生效**：用户在 `ACCEPTOR_ALLOWLIST` 内签字，写 `criterion_experiments.jsonl`；
5. **回滚**：单文件可 `git revert`，账本记 `rollback`。

## 4. 与既有机制的接线（不新造）

- 台账 `risk_ledger.json` 的 `occurrences`/`status` 仍是失败事实源，本 SOP 只加「修订实验」这一层账，**不替代**、不双写；
- `reflection`/`workflow_changes` 记录工作流侧变更，与本账本的「判据侧变更」分列；
- 与 02 §四「重复失败处置」互补：02 说「怎么处置一条失败」，本文件说「判据因此要怎么改、改完怎么证明没变松」。

## 5. 后续（不在本窗）

- 实文件 `criterion_experiments.jsonl` 创建＋首条样例＝随下一次真实判据修订（需授权）；
- `criterion_regression.py` 只读脚本＝窗口 B（P1-4）；
- 账本进 `verify` 只读校验（每条 `conclusion=win` 是否有 `regression_ref`）＝窗口 B。
