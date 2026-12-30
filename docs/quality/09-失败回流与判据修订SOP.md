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

### 1.1 失败从该层重跑（12-27 补，来源 CJ4：携程 P0-4＋京东 P2-3）

LayeredJudge 的执行序是固定的（代码锚点 `src/engine/judge.py`：`evaluate()` :1022 → `_evaluate_trace()` 内先 `precondition_verdict()` :1075，无前置结论再 `_rule_based()` :1167/:1261，最后才到 LLM 裁判层）。**回流时不必整链重跑：定位失败落在哪一层，就从那一层重跑**，上游已产出的确定性结论不重算：

| 失败落点 | 识别特征 | 重跑方式 | 重跑时不要做什么 |
|---|---|---|---|
| 前置确定性分支（`provider_blocked`／`harness_error`／`output_truncated`／`policy_blocked`） | `failure_class` ∈ 环境类（`precondition_failed`/`unknown`），`data_valid=False` | **整个 case 重跑**（模型本轮没被测到，没有有效观测可复用）；其中 `provider_blocked` 是云厂商内容审核拦截，**重试解决不了**，换样本或放弃 | 不要把这类失败记进模型能力分母（纪律 3），也不要离线回放复判——回放入口 `precondition_verdict`＋`_rule_based` 同源可复算，但样本本身无效 |
| 规则层 `_rule_based` | `judge_layer` 为确定性层、结论可复算 | **离线回放**即可（`rejudge --report-only` 零 token／`criterion_regression.py`），不必重跑模型也不必重跑 agent | 不要为此消耗模型调用；回放前先确认 `workspace` 在盘（见 13 号「回放盲区」教训） |
| LLM 裁判层 | `judge_layer` 为 `llm`、`is_fallback=True` 或 `judge_failure` 非空（跨层矛盾等） | **只重放裁判**：用已落盘的 trace/results 重新过裁判（`rejudge.py`），不重跑被评 agent | 不要顺手重跑整批模型；裁判失败的根因先看 `detect_judge_failure` 给的证据 |
| Harness 执行失败 | `trace.is_success=False` 且非 `provider_blocked` | 先修环境/沙箱，再整 case 重跑 | 不要把 harness 坏当成模型失败记台账 |

> 口径提醒：本节说的「重跑」是**失败样本的复测通道**，与 §2 的「判据修订实验」是两件事——复测不改判据、不产生 `criterion_experiments` 条目；只有复测结论与历史结论系统性背离且归因到判据本身时，才升级进 §2 账本。

### 1.2 归因写作口径：三列写法与根因四步法（12-30 补，来源 13 号底稿 D13-1）

- **三列写法**（快手第七期韩增波场「成本占比→产生原因→破局方向」与吴潇轩场「判据失效 vs 被测失效」合并）：归因记录统一写成 **原因 → 归属层 → 可执行动作** 三列。归属层沿用 `failure_class` 七类与 K06「判据问题还是产品问题」两段式；**判据本身不成立**不新增第八个 failure_class（动分母语义须拍板），而是在归属层标「判据缺陷」、动作列直接指进 §2 修订实验账本——与 §1 表第二行同路，不双轨。
- **根因四步法**（AWS AgentOps：结论＝现象＋依据＋影响＋建议）：每条归因结论须能答四句——现象（哪条 case／哪一步失败了）、依据（`evidence_span`／trace 行／终态快照，不接受「看起来是」）、影响（进不进能力分母、是否 Critical、是否波及同簇）、建议（修判据／修 Harness／修被测／维持 open 四选一，对应本节处置支路）。缺「依据」一句的归因不得进台账追写。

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
7. **失败样本进入下一批 dev set 的最长时延**（12-30 补，来源 15 号底稿 D13-14）：按失败类别分档——Critical 立即进入下一批 dev set（不隔夜）、High 随下一批、Medium 与低风险随代际切换；超时未进即在看板点名。**分档只决定排期**，不改变该失败在台账里的 `status`（不因「要回流」就先改成 `resolved`）。
8. **回流超时登记为流程缺陷，而不是样本遗漏**（12-30 补）：超时未回流的失败样本记 `pending`／`process_defect`，**不写成「样本未观测」**——后者会把它从统计里抹掉，让「没回流」看起来像「没发生」。这条与 §3 第 6 条的 `metrics_after_status: "pending"` 同一口径：**缺采集就写缺采集，不留空、不用旧值凑。**

> 第 7／8 两条只立**口径与时限**，不设罚则（沿用 §3 开头）；时限本身不引用任何外部材料的时间数字——本项目是个人项目，时限按本仓实际排期定，不照搬他人团队的节奏。

## 4. 与既有机制的接线（不新造）

- 台账 `risk_ledger.json` 的 `occurrences`/`status` 仍是失败事实源，本 SOP 只加「修订实验」这一层账，**不替代**、不双写；
- `reflection`/`workflow_changes` 记录工作流侧变更，与本账本的「判据侧变更」分列；
- 与 02 §四「重复失败处置」互补：02 说「怎么处置一条失败」，本文件说「判据因此要怎么改、改完怎么证明没变松」。

## 5. 后续（不在本窗）

- 实文件 `criterion_experiments.jsonl` 创建＋首条样例＝随下一次真实判据修订（需授权）；
- `criterion_regression.py` 只读脚本＝窗口 B（P1-4）；
- 账本进 `verify` 只读校验（每条 `conclusion=win` 是否有 `regression_ref`）＝窗口 B。
