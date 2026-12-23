# 判据修订回归回放报告（`regression_ref` 载体）

本目录存 [`scripts/criterion_regression.py`](../../../scripts/criterion_regression.py) 的产物：把历史 run 的每条 attempt 用**当前判据代码**重跑确定性规则层，与落盘原结论逐条对比后的分桶报告。它是 [`docs/quality/09`](../09-失败回流与判据修订SOP.md) §2 里 `regression_ref` 字段指向的证据——**每次判据修订必须附一份编号**（无条目的修订不进 `published`）。

## 命名与重生成

- 文件名＝报告编号：`creg-<YYYYMMDD>-<翻转签名摘要 8 位>`。编号由「日期 + 非 same 且可复判的翻转集合摘要」**确定性派生**（同输入同 id，不依赖账本自增）。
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
| `undeterminized` | 历史出自 `rule`、当前规则层不再判定 → **确定性放松**，须人工看 | **能**（最该盯的一桶） |
| `llm_dependent` | 历史出自 `llm` 层、当前规则层也不判 → **离线不可复判** | 否（诚实缺口） |
| `other_layer` | 历史出自 `trajectory`／`jcv_audit`／`local_fallback` 等非规则层 → 同样**离线不可复判** | 否（诚实缺口） |
| `not_recomputable` | 缺 trace／缺 case／重放异常／工作区不在盘 | 否（不可复判） |

**`undeterminized` 与 `other_layer` 的分工**（12-23 修正）：旧版本把「历史结论不是出自 `rule`」一律塞进 `undeterminized`，等于把一批**无问题**条目摆进「须人工看」桶；现按历史层三路分判——只有真出自 `rule` 的才叫「确定性放松」，其余两层归入不可复判侧。

## 读这份报告必须知道的三个前提

1. **诚实缺口不因「没翻红」而消失**：`llm_dependent` + `other_layer` 是离线复判不了的条目（历史结论出自需要裁判的层）。本报告只能证明**确定性规则层**没被改松／改严，不能证明那部分结论没问题。
2. **取题口径逐场对齐跑批**：每场 run 用它自己 `config.json` 里记的 `dataset`（现役 5 场均为 `cases/core_suite.jsonl`）。**不合并 `cases/*.jsonl`**——同一 id 在多个文件里各有一份定义，实测 461 个 id 里 271 个重复、其中 222 对的判定输入本身不一致，合并等于碰运气挑一版。
3. **工作区必须在盘**：`op=equals`／`op=contains` 断言要读现场文件正文（见 `src/engine/state.py` 的 `_judge_assertion`）。工作区被清理／克隆态没落盘时，规则层会按「未达期望」处理，把一批条目**伪造成** `tightened`；此时本工具降级记 `not_recomputable`（`why=workspace_missing`），**不把「读不到文件」当成「判据变严」**。

## 本目录现有报告

| 编号 | 扫描范围 | 结论摘要 |
|---|---|---|
| [`creg-20261223-c392ebf6`](creg-20261223-c392ebf6.md) | 现役代 5 场 run／1277 条记录 | `loosened=0`／`tightened=0`／`not_recomputable=0`；可复判 150 条，`llm_dependent` 1074 条、`other_layer` 53 条为诚实缺口 |

## 边界

- 本目录**只存报告**，不存账本：`criterion_experiments.jsonl`（含 `conclusion=win/regress/boundary` 与签字）按 09 §5 随下一次**真实判据修订**创建，需要授权，且签字须由人在 `ACCEPTOR_ALLOWLIST` 内签。
- 报告**不阻断**任何流程：`conclusion` 与签字由人裁决（09 §3.4），脚本只负责把差异分桶摆出来。
