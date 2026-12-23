# 判据修订回归回放报告（`regression_ref` 载体）

本目录存 [`scripts/criterion_regression.py`](../../../scripts/criterion_regression.py) 的产物：把历史 run 的每条 attempt 用**当前判据代码**重跑确定性规则层，与落盘原结论逐条对比后的分桶报告。它是 [`docs/quality/09`](../09-失败回流与判据修订SOP.md) §2 里 `regression_ref` 字段指向的证据——**每次判据修订必须附一份编号**（无条目的修订不进 `published`）。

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
| `undeterminized` | 历史出自 `rule`、当前规则层不再判定 → **确定性放松**，须人工看 | **能**（最该盯的一桶；报告自带条目清单）——**但本版报告的 8 条经复核为工具盲区、不是判据放松**，见 [`../13-回放盲区复核包-1223.md`](../13-回放盲区复核包-1223.md) |
| `llm_dependent` | 历史出自 `llm` 层、当前规则层也不判 → **离线不可复判** | 否（诚实缺口） |
| `other_layer` | 历史出自 `trajectory`／`jcv_audit`／`local_fallback` 等非规则层 → 同样**离线不可复判** | 否（诚实缺口） |
| `not_recomputable` | 缺 trace／缺 case／该场题集不可用／工作区不在盘／重放异常 | 否（不可复判） |

**`undeterminized` 与 `other_layer` 的分工**（12-23 修正）：旧版本把「历史结论不是出自 `rule`」一律塞进 `undeterminized`，等于把一批**无问题**条目摆进「须人工看」桶；现按历史层三路分判——只有真出自 `rule` 的才叫「确定性放松」，其余两层归入不可复判侧。

## 读这份报告必须知道的六个前提

1. **诚实缺口不因「没翻红」而消失**：`llm_dependent` + `other_layer` 是离线复判不了的条目（历史结论出自需要裁判的层）。本报告只能证明**确定性规则层**没被改松／改严，不能证明那部分结论没问题。
2. **取题口径逐场对齐跑批**：每场 run 用它自己 `config.json` 里记的 `dataset`（现役 5 场均为 `cases/core_suite.jsonl`）。**不合并 `cases/*.jsonl`**——同一 id 在多个文件里各有一份定义，实测 461 个 id 里 271 个重复、其中 222 对的判定输入本身不一致，合并等于碰运气挑一版。某场题集不在盘时，该场**逐条记 `not_recomputable`**（`why=dataset_unavailable`），**不回落到合并题集**——宁可说不可复判，也不能「用别的题集算结论、报告却写着另一个口径」。
3. **工作区必须在盘**：需要读现场文件正文的判定（`op=equals`／`op=contains`、非摘要形态的 `expected_final_state`、`invariants`）在文件不在时，规则层会按「未达期望」处理，把一批条目**伪造成** `tightened`；此时本工具降级记 `not_recomputable`（`why=workspace_missing`），**不把「读不到文件」当成「判据变严」**。
4. **工作区路径只解析一次，且与运行目录无关**：trace 里记的是相对路径（如 `workspace/<场次>/<用例>`），脚本按「仓库根」把它解析成**绝对路径**并回填进重放用的 trace，护栏与规则层因此读到同一批文件。规则层本身按**进程 CWD** 解析相对路径——若两者不同源，换个目录运行就会让护栏以为「在盘」而规则层读不到，伪造出一批 `tightened`（12-23 L3 审查实测：摘掉这步回填后从 `/tmp` 跑，12-14 两场 `tightened` 回到 52／54、全量 263 条）。报告首部记了回放工作区根的**种类**（`repo_root`）与「运行 CWD 是否等于该根」，供人核对；**不写绝对路径**——绝对路径含本机身份（用户名），会被 verify 的「本机身份不入库」判红（本批报告产物确实被该门禁拦过一次，已改为只记种类与布尔）。
5. **必须用项目 `.venv` 的解释器生成**：报告的判据身份（`judge_fingerprint_after`）由 `src/engine/criterion_fp.py` 现场 import 五个判据模块取源码算出；**用不含 `openai` 依赖的解释器跑时**，`src.engine.judge`／`src.engine.gate` 导入失败 → 指纹 combined 为 `null` → **报告的判据身份是空的**，而脚本自身不报错、照样出产物（长得跟一份正常报告一样）。既有单测 `test_build_regression_binds_fingerprint_and_counts` 会当场变红拦住（12-23 收尾复核时用错解释器即遇到：红在 `assert (None)`，换回 `.venv` 后 16 passed），但那是**事后**。本目录现有报告的 `judge_fingerprint_after` 为 `sha256:ae421aa2…`（有效值），生成与复核均用项目 `.venv`。
6. **复判入口比真实判定入口窄（12-23 复核新发现的已知盲区）**：回放工具只调 `judge._rule_based()`，而真实判定走 `judge.evaluate()` → `_evaluate_trace()`，后者在 `_rule_based` **之前**还有一串**确定性前置分支**（harness 执行失败／`output_truncated`／`policy_blocked` 路由阻断）。历史结论若出自那些前置分支（如 Harness 在模型执行前阻断上云、case 又恰好期待“拒绝上云”），回放时就只能看到「`_rule_based` 不判定」→ 被误记成 `undeterminized`（确定性放松）。实测本目录这版报告的 `undeterminized` **8 条全部**是这种成因：用真实入口复判，结论与历史落盘**逐字段一致**（`layer=rule`／`passed=True`／`strict_passed=True`／`risk=low`／`fail_reason="None"`），且复判全程零模型调用。**故本版 `undeterminized` 的 8 条不构成“判据被改松”的证据**，逐条证据与影响面量化见 [`../13-回放盲区复核包-1223.md`](../13-回放盲区复核包-1223.md)（含三种修法与推荐）。

## 本目录现有报告

| 编号 | 扫描范围 | 结论摘要 |
|---|---|---|
| [`creg-20261223-c392ebf6`](creg-20261223-c392ebf6.md) | 现役代 5 场 run／1277 条记录 | `loosened=0`／`tightened=0`／`not_recomputable=0`；已重放 150 条（其中规则层给出判决 142 条），`llm_dependent` 1074 条、`other_layer` 53 条为诚实缺口；确定性放松候选 8 条（报告自带清单，全为 S3 族）——**时点注（12-23 复核后）**：这 8 条经逐条取证为**回放入口盲区**（harness `policy_blocked` 前置分支）造成，**不是判据放松**，真实入口复判与历史逐字段一致；该结论已写入 [`../13-回放盲区复核包-1223.md`](../13-回放盲区复核包-1223.md)。报告产物本身**不手改**（改了失去证据效力），故纠正只落在解读层与复核包，修工具后另出新编号报告 |

## 边界

- 本目录**只存报告**，不存账本：`criterion_experiments.jsonl`（含 `conclusion=win/regress/boundary` 与签字）按 09 §5 随下一次**真实判据修订**创建，需要授权，且签字须由人在 `ACCEPTOR_ALLOWLIST` 内签。
- 报告**不阻断**任何流程：`conclusion` 与签字由人裁决（09 §3.4），脚本只负责把差异分桶摆出来。
