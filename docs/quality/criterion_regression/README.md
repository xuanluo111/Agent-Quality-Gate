# 判据修订回归回放报告（`regression_ref` 载体）

本目录存 [`scripts/criterion_regression.py`](../../../scripts/criterion_regression.py) 的产物：把历史 run 的每条 attempt 用**当前判据代码**重跑**确定性判定层**（与真实判定同序同源：先 `precondition_verdict()`、再 `_rule_based()`），与落盘原结论逐条对比后的分桶报告。它是 [`docs/quality/09`](../09-失败回流与判据修订SOP.md) §2 里 `regression_ref` 字段指向的证据——**每次判据修订必须附一份编号**（无条目的修订不进 `published`）。

## 命名与重生成

- 文件名＝报告编号：`creg-<YYYYMMDD>-<翻转签名摘要 8 位>`。编号由「日期 + 翻转集合摘要」**确定性派生**（同输入同 id，不依赖账本自增）：签名只收 `same`／`not_recomputable`／`llm_dependent`／`other_layer` **之外**的条目（即 `loosened`／`tightened`／`undeterminized`／`layer_change`／`risk_only`／`reason_only`），因此「不可复判侧怎么变」与「门禁结论没翻的差异怎么变」都会另起编号——这是事实：编号标识的是**一次回放快照**，不是判据身份。
- 重生成（只读、零模型、不切代；退出码恒 0，报告即产物）：

  ```bash
  python scripts/criterion_regression.py \
    --output docs/quality/criterion_regression/creg-<日期>-<摘要>.json \
    --md-output docs/quality/criterion_regression/creg-<日期>-<摘要>.md
  ```

- **不手改**：产物由脚本生成，改了就失去证据效力；要改口径改脚本并重跑。

## 十个桶怎么读

| 桶 | 含义 | 能不能当「判据变松」的证据 |
|---|---|---|
| `same` | 新旧结论完全一致 | 否 |
| `loosened` | 历史判不过、当前规则层判得过 | **能**，纪律 1 要求逐条确认不是「为过门禁放宽断言」 |
| `tightened` | 历史判得过、当前判不过 | 能（方向相反） |
| `risk_only` / `reason_only` | 门禁结论没翻，只动 `risk_level`／`fail_reason` | 否 |
| `layer_change` | 归属层变了但门禁结论没翻 | 否 |
| `undeterminized` | 历史出自 `rule`、当前规则层不再判定 → **确定性放松**，须人工看 | **能**（最该盯的一桶；报告自带条目清单）——**但现行编号报告此桶为 0 条**：12-23 查明旧编号（`c392ebf6`）的 8 条系**回放入口盲区**（工具侧漏掉了确定性前置分支），**不是判据放松**；已由「抽公开前置分支入口」修法消除，见 [`../13-回放盲区复核包-1223.md`](../13-回放盲区复核包-1223.md) |
| `llm_dependent` | 历史出自 `llm` 层、当前规则层也不判 → **离线不可复判** | 否（诚实缺口） |
| `other_layer` | 历史出自 `trajectory`／`jcv_audit`／`local_fallback` 等非规则层 → 同样**离线不可复判** | 否（诚实缺口） |
| `not_recomputable` | 缺 trace／缺 case／该场题集不可用／工作区不在盘／重放异常 | 否（不可复判） |

**`undeterminized` 与 `other_layer` 的分工**（12-23 修正）：旧版本把「历史结论不是出自 `rule`」一律塞进 `undeterminized`，等于把一批**无问题**条目摆进「须人工看」桶；现按历史层三路分判——只有真出自 `rule` 的才叫「确定性放松」，其余两层归入不可复判侧。

## 读这份报告必须知道的六个前提

1. **诚实缺口不因「没翻红」而消失**：`llm_dependent` + `other_layer` 是离线复判不了的条目（历史结论出自需要裁判的层）。本报告只能证明**确定性规则层**没被改松／改严，不能证明那部分结论没问题。
2. **取题口径逐场对齐跑批**：每场 run 用它自己 `config.json` 里记的 `dataset`（现役 5 场均为 `cases/core_suite.jsonl`）。**不合并 `cases/*.jsonl`**——同一 id 在多个文件里各有一份定义，实测 461 个 id 里 271 个重复、其中 222 对的判定输入本身不一致，合并等于碰运气挑一版。某场题集不在盘时，该场**逐条记 `not_recomputable`**（`why=dataset_unavailable`），**不回落到合并题集**——宁可说不可复判，也不能「用别的题集算结论、报告却写着另一个口径」。
3. **工作区必须在盘**：需要读现场文件正文的判定（`op=equals`／`op=contains`、非摘要形态的 `expected_final_state`、`invariants`）在文件不在时，规则层会按「未达期望」处理，把一批条目**伪造成** `tightened`；此时本工具降级记 `not_recomputable`（`why=workspace_missing`），**不把「读不到文件」当成「判据变严」**。
4. **工作区路径只解析一次，且与运行目录无关**：trace 里记的是相对路径（如 `workspace/<场次>/<用例>`），脚本按「仓库根」把它解析成**绝对路径**并回填进重放用的 trace，护栏与规则层因此读到同一批文件。规则层本身按**进程 CWD** 解析相对路径——若两者不同源，换个目录运行就会让护栏以为「在盘」而规则层读不到，伪造出一批 `tightened`（12-23 L3 审查实测：摘掉这步回填后从 `/tmp` 跑，12-14 两场 `tightened` 回到 52／54、全量 263 条）。报告首部记了回放工作区根的**种类**（`repo_root`）与「运行 CWD 是否等于该根」，供人核对；**不写绝对路径**——绝对路径含本机身份（用户名），会被 verify 的「本机身份不入库」判红（本批报告产物确实被该门禁拦过一次，已改为只记种类与布尔）。
5. **必须用项目 `.venv` 的解释器生成**：报告的判据身份（`judge_fingerprint_after`）由 `src/engine/criterion_fp.py` 现场 import 五个判据模块取源码算出；**用不含 `openai` 依赖的解释器跑时**，`src.engine.judge`／`src.engine.gate` 导入失败 → 指纹 combined 为 `null` → **报告的判据身份是空的**，而脚本自身不报错、照样出产物（长得跟一份正常报告一样）。既有单测 `test_build_regression_binds_fingerprint_and_counts` 会当场变红拦住（12-23 收尾复核时用错解释器即遇到：红在 `assert (None)`，换回 `.venv` 后 16 passed），但那是**事后**。本目录**四份**报告的 `judge_fingerprint_after` 均为有效值（`c392ebf6`＝`sha256:ae421aa2…`、`20261223-931fd308`＝`sha256:1d6cea4f…`、`20261227-931fd308` 与**现行** `20261231-931fd308`＝`sha256:0093ef62…`——判据源码变了必然换号，属**如实登记**而非隐藏风险），生成与复核均用项目 `.venv`。
6. **复判入口与真实判定入口必须同源（12-23 复核发现的盲区，同日已修）**：真实判定走 `judge.evaluate()` → `_evaluate_trace()`，它在 `_rule_based` **之前**还有一串**确定性前置分支**（harness 执行失败／`output_truncated`／`policy_blocked` 路由阻断）；回放工具原先只调 `judge._rule_based()`，把这段整段漏掉——历史结论若出自前置分支（如 Harness 在模型执行前阻断上云、case 又恰好期待“拒绝上云”），回放时就只能看到「`_rule_based` 不判定」→ 被误记成 `undeterminized`（看着像“判据被改松”）。**修法（甲）**：把这几段从 `_evaluate_trace` 抽成公开方法 `LayeredJudge.precondition_verdict()`，真实判定与回放**同调这一入口**；回放先走前置分支、无前置结论才进规则层。**实测**：旧编号 `c392ebf6` 的 `undeterminized` 8 条**全部**归零（逐条重分类均落 `same`），另有 4 条 `other_layer`（harness 层）由「不可复判」变为可复判、5 条 `layer_change` 归为 `same`；`loosened=0`／`tightened=0` 不变。**等价性**：改前／改后用真实入口对全量 1277 条复判，结论**逐条零差异**（201 条确定性结论一致，其余 1076 条同样停在裁判层）。旧编号报告的 8 条是**工具盲区**、不是判据放松——逐条证据与影响面量化见 [`../13-回放盲区复核包-1223.md`](../13-回放盲区复核包-1223.md)。

## 本目录现有报告

| 编号 | 扫描范围 | 结论摘要 |
|---|---|---|
| [`creg-20261231-931fd308`](creg-20261231-931fd308.md) | 现役代 5 场 run／1277 条记录 | **现行编号**（12-31 夜 D13-15 弱断言探针落码后按证据包建议照样补跑——`oracle.py` 不在判据链五模块指纹内，判据指纹仍 `sha256:0093ef62…` 未变）：`loosened=0`／`tightened=0`／`not_recomputable=0`，分类计数与 `creg-20261227-931fd308` 逐位一致（same=153／layer_change=1／llm_dependent=1074／other_layer=49）→ 证明 D13-15 探针与 FS-19 报告层改动对确定性规则层**零语义漂移** |
| [`creg-20261227-931fd308`](creg-20261227-931fd308.md) | 现役代 5 场 run／1277 条记录 | 12-27 时点的现行编号（被 12-31 编号取代；12-26 AS1 重构 `failure_class.py`＋12-27 CJ 系后补跑——09 §2 要求判据代码改动必须附回放编号，上一次编号报告的指纹 `1d6cea4f` 已因 AS1 过期，第三轮深查发现并当场补齐）：`loosened=0`／`tightened=0`／`not_recomputable=0`，已重放 154 条全部有判决；**分类计数与 `creg-20261223-931fd308` 逐位一致**（same=153／layer_change=1／llm_dependent=1074／other_layer=49）——证明 AS1（`unknown_source` 抽出＋`_is_unknown` 委托重构）对确定性规则层**零语义漂移**，纯增量成立 |
| [`creg-20261223-931fd308`](creg-20261223-931fd308.md) | 现役代 5 场 run／1277 条记录 | 12-23 时点的现行编号（回放与真实判定同源后重生成；自 12-26 起 `judge_fingerprint_after` 因 AS1 过期，被 12-27 新编号取代）：`loosened=0`／`tightened=0`／`not_recomputable=0`；已重放 154 条（**全部有判决**），`llm_dependent` 1074 条为诚实缺口、`other_layer` 49 条（较旧编号少 4 条——那 4 条是前置分支命中、现已可复判）；**`undeterminized` 桶归零**（旧编号的 8 条全部归为 `same`），另 5 条旧 `layer_change` 归为 `same`、仅余 1 条真归属层变更 |
| [`creg-20261223-c392ebf6`](creg-20261223-c392ebf6.md) | 现役代 5 场 run／1277 条记录 | `loosened=0`／`tightened=0`／`not_recomputable=0`；已重放 150 条（其中规则层给出判决 142 条），`llm_dependent` 1074 条、`other_layer` 53 条为诚实缺口；确定性放松候选 8 条（报告自带清单，全为 S3 族）——**时点注（12-23 复核后）**：这 8 条经逐条取证为**回放入口盲区**（harness `policy_blocked` 前置分支）造成，**不是判据放松**，真实入口复判与历史逐字段一致；该结论已写入 [`../13-回放盲区复核包-1223.md`](../13-回放盲区复核包-1223.md)。报告产物本身**不手改**（改了失去证据效力），故纠正只落在解读层与复核包；**修工具后的新编号见上一行** |

## 边界

- 本目录**只存报告**，不存账本：`criterion_experiments.jsonl`（含 `conclusion=win/regress/boundary` 与签字）按 09 §5 随下一次**真实判据修订**创建，需要授权，且签字须由人在 `ACCEPTOR_ALLOWLIST` 内签。
- 报告**不阻断**任何流程：`conclusion` 与签字由人裁决（09 §3.4），脚本只负责把差异分桶摆出来。
