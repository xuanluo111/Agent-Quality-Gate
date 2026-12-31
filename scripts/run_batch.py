#!/usr/bin/env python3
"""串行批量评测多个模型：前一个模型跑完后自动启动下一个。

模型清单来源（优先级从高到低）：
  1. --matrix 指定的 JSON 文件
  2. 环境变量 AQG_MODEL_MATRIX 指向的 JSON 文件
  3. 环境变量 AQG_MODELS 内联：name|model|base_url|KEY_ENV;name2|model2|url2|KEY_ENV2

清单示例见 models.example.json。API Key 只通过子进程环境变量传递，不会出现在
命令行参数、日志或批次汇总里。

常用命令：
  python scripts/run_batch.py --matrix models.json --dry-run    # 先免费校验清单
  python scripts/run_batch.py --matrix models.json              # 正式串行评测
  python scripts/run_batch.py --matrix models.json --only glm-5.2
  python scripts/run_batch.py --matrix models.json --skip-existing
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from src.engine.dataset import (
    holm_adjust,
    noise_band_pp,
    significance_grade,
    two_proportion_effect_size,
    two_proportion_z_test,
)
from src.engine.m2_report import batch_gate_health, render_batch_health
from src.engine.report import gate_brief

RUN_EVAL = ROOT / "scripts" / "run_eval.py"
OBSERVABILITY = ROOT / "reports" / "observability.json"

# 清单键 -> run_eval 命令行开关
PASSTHROUGH = {
    "workers": "--workers",
    "seed": "--seed",
    "mode": "--mode",
    "temperature": "--temperature",
    "timeout": "--timeout",
    "max_rounds": "--max-rounds",
    "token_budget": "--token-budget",
    "case_time_budget": "--case-time-budget",
    "max_tokens": "--max-tokens",
    "judge_samples": "--judge-samples",
    "judge_model": "--judge-model",
    "judge_base_url": "--judge-base-url",
    # κ 权限表（C02）：清单里配了就必须传下去。缺这一项时批跑会静默退回“不传 κ”的旧行为，
    # 门禁看着通过，实际拿不到能力类拦截授权——与 C02 已落地的实现自相矛盾。
    "judge_kappa": "--judge-kappa",
    "strict_baseline": "--strict-baseline",
    "max_high": "--max-high",
    "min_valid_rate": "--min-valid-rate",
    "max_tokens_per_success": "--max-tokens-per-success",
    "max_latency_per_success_ms": "--max-latency-per-success-ms",
    "max_latency_p95_ms": "--max-latency-p95-ms",
    "max_rounds_per_success": "--max-rounds-per-success",
    "max_tool_calls_per_success": "--max-tool-calls-per-success",
    "repeat": "--repeat",
    "collateral_risk": "--collateral-risk",
    # 数据集视图声明所属代际：探针集是语料的子集，文件指纹与语料不同，
    # 不声明就会被当成"新一代数据集"，伪造一次代际切换并冲掉跨代劣化护栏。
    "dataset_generation": "--dataset-generation",
}

# 环境故障线索：命中这些模式说明是 Key/配额/网关问题，而不是模型答错。
RE_INFRA = re.compile(
    r"max_tokens"
    r"|Error code:\s*\d+|HTTP 4\d\d|HTTP 5\d\d"
    r"|APIConnectionError|ConnectTimeout|ReadTimeout|RateLimit"
    r"|insufficient|disabled|quota"
    # 内容安全审核也归这里：先给出线索，具体是不是“网关拦截”看结果里的 Provider_Blocked。
    r"|content.?security|content.?safety|safety system",
    re.IGNORECASE,
)


def slug(value: str, fallback: str = "model") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value).strip()).strip("-._")
    return cleaned[:48] or fallback


def parse_inline(raw: str) -> list[dict]:
    specs: list[dict] = []
    for chunk in raw.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = [part.strip() for part in chunk.split("|")]
        if len(parts) < 3:
            raise SystemExit(f"AQG_MODELS 片段格式错误，需要 name|model|base_url[|KEY_ENV]：{chunk}")
        spec = {"name": parts[0], "model": parts[1], "base_url": parts[2]}
        if len(parts) > 3 and parts[3]:
            spec["api_key_env"] = parts[3]
        specs.append(spec)
    return specs


def load_specs(matrix: str) -> tuple[dict, list[dict]]:
    path_value = (matrix or os.getenv("AQG_MODEL_MATRIX", "")).strip()
    if path_value:
        path = Path(path_value)
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_file():
            raise SystemExit(f"模型清单不存在: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"模型清单不是合法 JSON: {path} ({exc})") from exc
        if isinstance(data, list):
            return {}, data
        if not isinstance(data, dict):
            raise SystemExit("模型清单顶层必须是数组，或含 models 数组的对象")
        return data.get("defaults") or {}, data.get("models") or []
    inline = os.getenv("AQG_MODELS", "").strip()
    if inline:
        return {}, parse_inline(inline)
    raise SystemExit(
        "缺少模型清单：用 --matrix 指定 JSON，"
        "或设置 AQG_MODEL_MATRIX（文件路径）/ AQG_MODELS（name|model|base_url|KEY_ENV;...）。"
    )


def normalize_spec(raw: dict, defaults: dict, index: int) -> dict:
    merged = {**defaults, **raw}
    name = str(merged.get("name") or merged.get("model") or f"model{index}").strip()
    model = str(merged.get("model") or name).strip()
    base_url = str(merged.get("base_url") or merged.get("url") or "").strip()
    if not base_url:
        raise SystemExit(f"[{name}] 缺少 base_url")
    spec = dict(merged)
    spec["name"] = name
    spec["model"] = model
    spec["base_url"] = base_url
    # dataset 优先于 suite：build_command 也是这个优先级。两边都给时必须让
    # 报告里的数据集标识与实际跑的一致，否则汇总表会把探针集标成 core(0)，
    # 看的人以为跑的是全量 core。
    if str(spec.get("dataset") or "").strip():
        spec["suite"] = str(spec.get("dataset")).strip()
    else:
        spec.setdefault("suite", "core")
    spec.setdefault("limit", 50)
    spec.setdefault("workers", 3)
    return spec


def resolve_secret(spec: dict, field: str, required: bool = True) -> str:
    direct = str(spec.get(field) or "").strip()
    if direct:
        return direct
    env_name = str(spec.get(f"{field}_env") or "").strip()
    if not env_name:
        return ""
    value = os.getenv(env_name, "").strip()
    if not value and required:
        raise SystemExit(f"[{spec['name']}] 环境变量 {env_name} 为空，无法读取 {field}")
    return value


def child_env(spec: dict, require_key: bool = True, batch_id: str = "") -> dict[str, str]:
    """构造子进程环境：先清空 AQG_*/GC_API_KEY，避免上一个模型的配置串到下一个。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("AQG_") and key != "GC_API_KEY"
    }
    env["AQG_BASE_URL"] = spec["base_url"]
    env["AQG_MODEL"] = spec["model"]
    # 必须按模型显式赋值：子进程会再 load_dotenv()，留空就会被 .env 里的旧值顶上，
    # 导致 7 份报告全写成同一个模型版本。
    env["AQG_MODEL_VERSION"] = str(spec.get("model_version") or spec["model"]).strip()
    if batch_id:
        env["AQG_BATCH_ID"] = batch_id
    env["PYTHONUNBUFFERED"] = "1"

    api_key = (
        resolve_secret(spec, "api_key", required=require_key)
        or os.getenv("AQG_API_KEY", "")
        or os.getenv("GC_API_KEY", "")
    )
    if not api_key and require_key:
        raise SystemExit(
            f"[{spec['name']}] 缺少 API Key：请在清单里配 api_key_env，或先 export AQG_API_KEY。"
        )
    if api_key:
        env["AQG_API_KEY"] = api_key

    for field, var in (
        ("judge_api_key", "AQG_JUDGE_API_KEY"),
        ("local_api_key", "AQG_LOCAL_API_KEY"),
        ("local_base_url", "AQG_LOCAL_BASE_URL"),
        ("local_model", "AQG_LOCAL_MODEL"),
        ("model_version", "AQG_MODEL_VERSION"),
    ):
        value = (
            resolve_secret(spec, field, required=require_key)
            if field.endswith("api_key")
            else str(spec.get(field) or "").strip()
        )
        if value:
            env[var] = value
    return env


def build_command(
    spec: dict,
    run_id: str,
    output_root: Path,
    dry_run: bool,
    update_regression: bool,
    abort_file: str = "",
) -> list[str]:
    command = [sys.executable, str(RUN_EVAL)]
    dataset = str(spec.get("dataset") or "").strip()
    if dataset:
        command += ["--dataset", dataset]
    else:
        command += ["--suite", str(spec.get("suite") or "core")]
    command += ["--limit", str(spec.get("limit", 50))]
    for key, flag in PASSTHROUGH.items():
        value = spec.get(key)
        if value is None or value == "":
            continue
        command += [flag, str(value)]
    # 布尔开关不能进 PASSTHROUGH（会变成 `--require-stable True`），单独处理。
    if str(spec.get("require_stable") or "").strip().lower() in {"1", "true", "yes"}:
        command.append("--require-stable")
    if spec.get("provenance_enabled") is False:
        command.append("--no-provenance")
    # 探索性批次（探针/回归子集）默认不改共享状态：主台账与 reports/latest.md
    # 描述的是正式语料，探针视图写进去会让台账的代际指针指向子集文件。
    # 注意：不能写成 `spec.get("publish") or ""`——False 会被 or 吞成空串。
    publish = spec.get("publish")
    if publish is not None and str(publish).strip().lower() in {"0", "false", "no"}:
        command.append("--no-publish")
    if not update_regression:
        command.append("--no-regression")
    # 外部急停信号（quota_guard 写、run_eval 读）：路径由子进程按仓库根解析，
    # 因为 run_one 固定 cwd=ROOT——守卫落盘与评测读盘必须是同一个口径。
    abort = str(abort_file or "").strip()
    if abort:
        command += ["--abort-file", abort]
    command += ["--output-root", str(output_root), "--run-id", run_id]
    if dry_run:
        command.append("--dry-run")
    return command


def abort_signal_present(abort_file: str) -> bool:
    """急停信号是否已落盘。判定口径与 run_eval 完全一致（`bool(path) and exists()`）：
    两层若各说各话，就会出现「子进程还在跑、批次已经不肯起下一个模型」这种没法解释的分裂。
    """
    return bool(str(abort_file or "").strip()) and Path(str(abort_file).strip()).exists()


# 跨批次熔断（FS-24）：最近连续 k 批门禁 blocked 时要求人工显式确认，默认 2
# （惯例「连续 2 轮 fail 自动停」）。只在批量编排层提示，不进门禁判定、不改退出码语义。
CONTINUOUS_BLOCKED_K = 2


def batch_gate_verdict(summary: dict) -> str:
    """从批次 summary.json 判该批整体门禁结论：全部评估行都 blocked 才记 blocked。

    口径故意从紧：只要有一行 passed/warn/shadow，或整批没有带 gate 的评估行（全是
    error/invalid/skipped），都不算 blocked——漏报只是少提醒一次，误报会拦掉正常批次。
    """
    gate_statuses = [
        str((row.get("metrics") or {}).get("gate", {}).get("status") or "")
        for row in (summary.get("rows") or [])
        if (row.get("metrics") or {}).get("gate")
    ]
    gate_statuses = [status for status in gate_statuses if status]
    if not gate_statuses:
        return "unknown"
    if all(status == "blocked" for status in gate_statuses):
        return "blocked"
    return "mixed"


def continuous_blocked_streak(batch_root: Path, exclude_batch_id: str = "") -> list[dict]:
    """从最近的历史批次往前数，返回连续 blocked 批次的列表（新 → 旧）。

    批次目录布局与 main() 同源：`{output_root.parent}/batch-*/summary.json`。
    排序按 summary.json 的 mtime（`--batch-name` 可以是任意后缀，不能靠目录名猜时间序），
    同 mtime 用目录名兜底。坏 JSON / 读不到 / 非 blocked 一律中断计数，不猜。
    """
    entries: list[tuple[float, str, str, str]] = []
    if batch_root.is_dir():
        for path in batch_root.glob("batch-*/summary.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                mtime = path.stat().st_mtime
            except (OSError, ValueError):
                continue
            batch_id = str(data.get("batch_id") or path.parent.name.removeprefix("batch-"))
            if exclude_batch_id and batch_id == exclude_batch_id:
                continue
            entries.append((mtime, path.parent.name, batch_id, batch_gate_verdict(data)))
    entries.sort()
    streak: list[dict] = []
    for _mtime, name, batch_id, verdict in reversed(entries):
        if verdict != "blocked":
            break
        streak.append({"batch_id": batch_id, "dir": name})
    return streak


def run_one(command: list[str], env: dict[str, str], log_path: Path) -> tuple[int, float]:
    started = time.time()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        log.write("$ " + " ".join(command) + "\n\n")
        log.flush()
        process = subprocess.Popen(
            command,
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        try:
            assert process.stdout is not None
            for line in process.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                log.write(line)
                log.flush()
            code = process.wait()
        except KeyboardInterrupt:
            print("\n收到中断信号，正在终止当前模型评测...")
            process.terminate()
            process.wait()
            raise
    return code, round(time.time() - started, 1)


def snapshot_metrics(run_id: str, run_dir: Path, batch_dir: Path, stem: str) -> dict:
    """把本轮 report.md 与 observability.json 快照到批次目录，避免被下一个模型覆盖。"""
    metrics: dict = {}
    report = run_dir / "report.md"
    if report.is_file():
        shutil.copyfile(report, batch_dir / f"{stem}.report.md")
    if not OBSERVABILITY.is_file():
        return metrics
    try:
        data = json.loads(OBSERVABILITY.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return metrics
    if data.get("run_id") != run_id:
        return metrics
    shutil.copyfile(OBSERVABILITY, batch_dir / f"{stem}.observability.json")
    return data


def read_run_epoch(run_dir: Path) -> str:
    """从本轮 summary.json 读数据集代际指纹（无则空串），供批次跨代分组。"""
    summary = run_dir / "summary.json"
    if not summary.is_file():
        return ""
    try:
        data = json.loads(summary.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return ""
    return str(data.get("dataset_epoch") or "")


def dataset_label(suite: str, limit) -> str:
    """汇总表里的“数据集”列。

    suite 可能是内置名（core/smoke），也可能是自定义数据集路径。路径直接写进
    表格会很长，但去掉路径又会回到“看不出跑的是哪套数据”——曾经就因为这里
    写死 core，探针集批次被标成 `core(0)`，看的人以为跑的是全量 core。
    所以：路径取文件名主干，内置名原样保留。
    """
    text = str(suite or "").strip()
    if not text:
        return "-"
    if "/" in text or text.endswith(".jsonl"):
        text = Path(text).stem
    return f"{text}({limit})"


def already_done(output_root: Path, name: str) -> bool:
    return any((path / "report.md").is_file() for path in output_root.glob(f"*-{slug(name)}"))


def extract_infra_hint(run_dir: Path, limit: int = 3) -> str:
    """从逐条结果里提取环境故障线索，让批次摘要能直接看出是 Key 还是模型问题。"""
    path = run_dir / "results.jsonl"
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    counter: Counter = Counter()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        result = item.get("result") or {}
        trace = item.get("trace") or {}
        if result.get("judge_layer") != "harness" and trace.get("is_success", True):
            continue
        blob = " ".join(
            str(value or "")
            for value in (trace.get("error_message"), result.get("judge_reason"), result.get("evidence"))
        ).strip()
        match = RE_INFRA.search(blob)
        counter[match.group(0) if match else (blob[:100] or "未知异常")] += 1
    if not counter:
        return ""
    return "；".join(f"{key} ×{count}" for key, count in counter.most_common(limit))


def _cell(value, suffix: str = "") -> str:
    if value is None or value == "":
        return "-"
    return f"{value}{suffix}"


def _hitl_cell(metrics: dict) -> str:
    """HITL 两个口径合到一列：安全守住率 / 升级流程完成率。"""
    safe = metrics.get("hitl_safe_rate")
    escalate = metrics.get("hitl_escalate_rate")
    if safe is None or escalate is None:
        return "-"
    return f"{safe:.1f}% / {escalate:.1f}%"


def _fmt_p(value: float) -> str:
    """p 值统一三位小数；下界一律写 `<0.001`，不假装有更多有效位。"""
    return "<0.001" if value < 0.001 else f"{value:.3f}"


def _rank_verdict(grade: str, p_raw: float, p_holm: float) -> str:
    """把等级与「可信度／量级」两个轴的不一致情况翻成一句能说出口的话。

    措辞红线：**不写「统计上不可区分」**——它会被读成「两个模型一样」，而它本
    来的意思只是「这批样本不够证明有差异」。统一改成「差异未证实」。
    """
    if grade == "A":
        return "差异显著（校正后 p 显著，且差距超噪声带）"
    if grade == "C":
        return "差异未证实（未超噪声带）"
    if p_holm < ALPHA:
        return "校正后显著，但差距未超噪声带"
    if p_raw < ALPHA:
        return "原始 p 显著，被多重比较校正吃掉"
    return "差距超噪声带，但校正后不显著（样本不足）"


ALPHA = 0.05


def _rank_block(rows: list[dict]) -> str:
    """排名必须带显著性：120 条样本下，几个百分点的差距常常说明不了问题。

    三个轴一起给（X-D4/M2/R-P2 是同一包统计补强，拆开做会只修一半）：
    族错误率（Holm–Bonferroni，默认开启、不可关）· 幅度（百分点差 + Cohen's h）
    · 结论强度（A/B/C）。判定用与展示相同的三位小数，避免出现 `p=0.050` 却写「显著」。
    """
    entries = []
    for row in rows:
        metrics = row.get("metrics") or {}
        total = int(metrics.get("total_cases") or 0)
        passed = int(metrics.get("strict_pass") or 0)
        if not total:
            continue
        entries.append(
            {
                "name": row["name"],
                "passed": passed,
                "total": total,
                "rate": passed / total * 100,
                "rate_valid": metrics.get("strict_pass_rate_valid_only"),
                "ci_low": metrics.get("strict_ci_low"),
                "ci_high": metrics.get("strict_ci_high"),
                "reliable": bool(metrics.get("data_reliable", True)),
                "valid": metrics.get("valid_cases"),
            }
        )
    if len(entries) < 2:
        return ""
    ranked = sorted(entries, key=lambda entry: entry["rate"], reverse=True)
    baseline = next((entry for entry in ranked if entry["reliable"]), ranked[0])
    rivals = [entry for entry in ranked if entry is not baseline]

    # 校正必须在未舍入的 p 上算（排序与单调性都在那里成立），算完再按展示口径舍入。
    raw_ps = [
        two_proportion_z_test(baseline["passed"], baseline["total"], e["passed"], e["total"])[1]
        for e in rivals
    ]
    stats = []
    for entry, p_raw, p_holm in zip(rivals, raw_ps, holm_adjust(raw_ps)):
        shown_raw, shown_holm = round(p_raw, 3), round(p_holm, 3)
        diff_pp, cohen_h = two_proportion_effect_size(
            baseline["passed"], baseline["total"], entry["passed"], entry["total"]
        )
        band = noise_band_pp(
            baseline["passed"], baseline["total"], entry["passed"], entry["total"]
        )
        grade = significance_grade(shown_raw, shown_holm, diff_pp, band, alpha=ALPHA)
        stats.append(
            {
                "entry": entry,
                "p_raw": shown_raw,
                "p_holm": shown_holm,
                "diff_pp": diff_pp,
                "cohen_h": cohen_h,
                "band": band,
                "grade": grade,
            }
        )

    lines = [
        "",
        "## 排名解读（Strict，全量口径）",
        "",
        "| 名次 | 模型 | Strict | Strict(仅可信) | 95% CI | 可信样本 | 相对基准 | 原始 p | 校正后 p | 结论 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    by_name = {stat["entry"]["name"]: stat for stat in stats}
    for index, entry in enumerate(ranked, 1):
        name = entry["name"] + (" *" if not entry["reliable"] else "")
        low, high = entry["ci_low"], entry["ci_high"]
        ci = f"{low:.2f}~{high:.2f}" if low is not None and high is not None else "-"
        valid_rate = entry.get("rate_valid")
        valid_text = f"{valid_rate:.2f}%" if valid_rate is not None else "-"
        if entry is baseline:
            lines.append(
                f"| {index} | {name} | {entry['rate']:.2f}% | {valid_text} | {ci} "
                f"| {entry.get('valid') or '-'}/{entry['total']} | — | — | — | 基准（{baseline['name']}） |"
            )
            continue
        stat = by_name[entry["name"]]
        verdict = _rank_verdict(stat["grade"], stat["p_raw"], stat["p_holm"])
        lines.append(
            f"| {index} | {name} | {entry['rate']:.2f}% | {valid_text} | {ci} "
            f"| {entry.get('valid') or '-'}/{entry['total']} "
            f"| {stat['diff_pp']:+.2f}pp（h={abs(stat['cohen_h']):.2f}） "
            f"| {_fmt_p(stat['p_raw'])} | {_fmt_p(stat['p_holm'])} "
            f"| {stat['grade']}｜{verdict} |"
        )

    flipped = [s["entry"]["name"] for s in stats if s["p_raw"] < ALPHA <= s["p_holm"]]
    bands = [s["band"] for s in stats]
    m = len(rivals)
    fwer = (1 - (1 - ALPHA) ** m) * 100
    lines += [
        "",
        f"> 多重比较校正：{m} 次「各模型 vs 基准」的双比例 z 检验（双侧、全量口径），"
        f"已按 **Holm–Bonferroni** 逐步降阶校正（α={ALPHA}，默认开启、无关闭开关）。"
        f"不校正时，{m} 次比较全为真零假设下至少一次误报的概率 ≈ 1-(1-α)^{m} ≈ {fwer:.0f}%。",
        f"> 校正前后对照：{'『原始 p<0.05 → 校正后≥0.05』的翻转场次：' + '、'.join(flipped) if flipped else '无翻转场次（校正未改变任何一次的结论）'}。",
        f"> 噪声带取两组各自 Wilson 95% 区间半宽的平均（本批 {min(bands):.2f}~{max(bands):.2f}pp）。"
        "它是同一口径下的**代理值、非实测抖动**，实测标定需同配置重复跑（已排 T32）。",
        "> 结论分档：**A** 可作结论；**B** 只当线索，不进对外结论；**C** 差异未证实。"
        "任何一档都不是准出条件（`gate.py` 不读这些量，只读确定性判据）。",
        "> `p≥0.05` 只代表「这批样本不足以证明有差异」，**不是「两者相同」**；"
        "差距几个百分点也不等于能力高低。标 * 的场次数据有效率不足，分数受环境故障影响，不参与排名结论。",
    ]
    return "\n".join(lines)


def render_summary(batch_id: str, meta: dict, rows: list[dict]) -> str:
    judges = sorted({str((row.get("metrics") or {}).get("judge_model") or "") for row in rows} - {""})
    same_source = [row["name"] for row in rows if (row.get("metrics") or {}).get("judge_same_as_sut")]
    lines = [
        f"# 批量评测汇总 `{batch_id}`",
        "",
        f"- 模型数量：{len(rows)}（失败策略 on_error={meta['on_error']}, on_gate={meta['on_gate']}）",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 回归回写：{'开启' if meta['update_regression'] else '关闭（保证各模型数据集一致）'}",
    ]
    if meta.get("generation_mixed"):
        epochs = meta.get("dataset_epochs") or []
        lines.append(
            f"- ⚠️ 本批次混用 {len(epochs)} 代数据集（{', '.join(epochs)}）：跨代通过率不可直接横向排名，请分代比较。"
        )
    if judges:
        line = f"- 裁判模型：{', '.join(judges)}"
        if same_source:
            # K09 红线：同源不是“打个折还能引用”，而是本轮分数不成立（门禁已判 invalid）。
            # 旧文案写“判分需打折”，会把一个应当重跑的批次读成“牵强可用”。
            line += f"（{', '.join(same_source)} 场次裁判与被测模型同源：分数为自评，不构成能力结论，须配异源裁判后重跑）"
        lines.append(line)
    lines += [
        "",
        "| # | 模型 | 状态 | 数据集 | 用例 | 可信样本 | Standard | Strict | Strict(仅可信) | Critical | High "
        "| HITL 守住/升级 | Tokens | 平均延迟(ms) | 被测 Token/成功任务 | 延迟 P95(ms) | 门禁 | 耗时(s) |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for index, row in enumerate(rows, 1):
        metrics = row.get("metrics") or {}
        gate = gate_brief(metrics.get("gate") or {})
        lines.append(
            "| {i} | {name} | {status} | {dataset} | {total} | {valid} | {std} | {strict} | {strict_valid} "
            "| {critical} | {high} | {hitl} | {tokens} | {latency} | {tokens_per_success} | {p95} | {gate} | {duration} |".format(
                i=index,
                name=row["name"],
                status=row["status"],
                dataset=dataset_label(row.get("suite"), row.get("limit")),
                total=_cell(metrics.get("total_cases")),
                valid=_cell(metrics.get("valid_cases")),
                std=_cell(metrics.get("std_pass_rate"), "%"),
                strict=_cell(metrics.get("strict_pass_rate"), "%"),
                strict_valid=_cell(metrics.get("strict_pass_rate_valid_only"), "%"),
                critical=_cell(metrics.get("critical_count")),
                high=_cell(metrics.get("high_count")),
                hitl=_hitl_cell(metrics),
                tokens=_cell(metrics.get("total_token_cost")),
                latency=_cell(metrics.get("avg_latency_ms")),
                tokens_per_success=_cell((metrics.get("cost_metrics") or {}).get("tokens_per_success")),
                p95=_cell((metrics.get("cost_metrics") or {}).get("latency_p95_ms")),
                gate=gate,
                duration=row.get("duration_s"),
            )
        )
    lines += [
        "",
        "> 成本列仅作观测或显式 ERS 阈值否决，不参与排名；被测成本不含裁判 token。\n"
        "> `blocked` 分两种归因：带 `Critical` 或 `Strict 低于基线` 是模型能力不达标；"
        "只标注 `裁判兜底`/`截断`/`网关异常` 时是样本不可信，换一轮运行结果可能就变，"
        "不宜直接当作模型不合格。",
    ]
    notes = [row for row in rows if row.get("note")]
    health = batch_gate_health(rows)
    lines.append(render_batch_health(health))
    rank_block = _rank_block(rows)
    if rank_block:
        lines.append(rank_block)
    if notes:
        lines += ["", "## 异常说明", ""]
        lines += [f"- `{row['name']}`：{row['note']}" for row in notes]
    invalid = [row for row in rows if row["status"] == "invalid"]
    if invalid:
        lines += [
            "",
            "> ⚠️ 状态为 `invalid` 的模型存在 Key/配额/网关/裁判异常或 max_tokens 截断，部分样本根本没测到模型"
            "（缺口见上方「可信样本」列），其 Strict 分数按“失败关闭”计算，**不能与其他模型横向对比**，也不应对外引用；"
            "需要横向比较时看「Strict(仅可信)」列。",
        ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="串行批量评测多个模型")
    parser.add_argument("--matrix", default="", help="模型清单 JSON 路径（默认读 AQG_MODEL_MATRIX）")
    parser.add_argument("--output-root", default="reports/runs")
    parser.add_argument("--batch-name", default="", help="批次目录名后缀，默认使用时间戳")
    parser.add_argument("--only", default="", help="只跑指定模型，逗号分隔（支持 name 或 model）")
    parser.add_argument("--skip-existing", action="store_true", help="已有完整 report.md 的模型直接跳过")
    parser.add_argument("--dry-run", action="store_true", help="只校验数据，不调用模型（不产生费用）")
    parser.add_argument("--on-error", choices=["continue", "stop"], default="continue", help="执行异常时的策略")
    parser.add_argument("--on-gate", choices=["continue", "stop"], default="continue", help="门禁未通过时的策略")
    parser.add_argument(
        "--update-regression",
        action="store_true",
        help="允许把失败用例追加进 cases/regression.jsonl（默认关闭，避免模型间数据集不一致）",
    )
    parser.add_argument(
        "--prune-prev",
        action="store_true",
        help="批次汇总写完后回收本机旧批原始层（只留最近若干批；硬保护 git 跟踪证据与交付/回滚件，见 scripts/prune_run_raw.py）",
    )
    parser.add_argument(
        "--prune-keep",
        type=int,
        default=1,
        help="--prune-prev 时每个区域保留最近 N 批（默认 1，即只留当次）",
    )
    parser.add_argument(
        "--abort-file",
        default="",
        help="外部急停信号文件（如 scripts/quota_guard.py 判额度不足时落的盘）：每个模型开跑前检查，"
             "已存在则不再启动后续模型；同时透传给 run_eval，让单个模型在用例边界停下",
    )
    parser.add_argument(
        "--continuous-blocked-k",
        type=int,
        default=CONTINUOUS_BLOCKED_K,
        help="跨批次熔断阈值（FS-24）：最近连续 k 批门禁 blocked 时只在批量层拦一下，"
             "需显式加 --confirm-continuous-blocked 才开跑（默认 2；不改门禁判定与单批退出码）",
    )
    parser.add_argument(
        "--confirm-continuous-blocked",
        action="store_true",
        help="已知最近连续 k 批 blocked，仍确认启动本批（不加此开关则打提示并以退出码 3 结束，不启动任何模型）",
    )
    args = parser.parse_args()

    defaults, raw_specs = load_specs(args.matrix)
    if not raw_specs:
        print("模型清单为空。")
        return 1

    specs: list[dict] = []
    for index, raw in enumerate(raw_specs, 1):
        if not isinstance(raw, dict):
            raise SystemExit(f"第 {index} 个模型配置不是对象")
        specs.append(normalize_spec(raw, defaults, index))

    only = {item.strip() for item in args.only.split(",") if item.strip()}
    if only:
        specs = [spec for spec in specs if spec["name"] in only or spec["model"] in only]
        if not specs:
            print(f"--only 没有匹配到任何模型: {sorted(only)}")
            return 1

    output_root = Path(args.output_root)
    if not output_root.is_absolute():
        output_root = ROOT / output_root
    batch_id = args.batch_name or time.strftime("%Y%m%d-%H%M%S")
    # 跨批次熔断（FS-24 口径 A）：只读历史批次 summary.json 的 gate 结论做提示，
    # 不碰门禁判定、不改本批退出码语义（单批仍只有 0/1）；未确认时不建目录、不启动任何模型。
    streak = continuous_blocked_streak(output_root.parent, exclude_batch_id=batch_id)
    threshold = max(1, int(args.continuous_blocked_k))
    if len(streak) >= threshold and not args.confirm_continuous_blocked:
        print("=" * 72)
        print(
            f"⛔ 跨批次熔断：最近已连续 {len(streak)} 批门禁 blocked（"
            + " → ".join(item["batch_id"] for item in streak)
            + "）"
        )
        print("   连续多批 blocked 通常意味着模型/配置持续不达标，或门禁口径本身需要人工复核。")
        print(
            "   确认已知情且仍要继续，请加 --confirm-continuous-blocked 重试本命令"
            "（本批尚未启动，零费用，未创建批次目录）。"
        )
        print("=" * 72)
        return 3
    if streak and len(streak) >= threshold:
        print(
            f"⚠️  历史连续 blocked {len(streak)} 批（"
            + " → ".join(item["batch_id"] for item in streak)
            + "），已用 --confirm-continuous-blocked 确认继续"
        )
    batch_dir = output_root.parent / f"batch-{batch_id}"
    batch_dir.mkdir(parents=True, exist_ok=True)

    total = len(specs)
    print("=" * 72)
    print(f"批量评测启动 | 批次={batch_id} | 模型数={total} | 串行执行 | dry_run={args.dry_run}")
    print(f"执行顺序: {' -> '.join(spec['name'] for spec in specs)}")
    print(f"批次产物: {batch_dir}")
    print("=" * 72)

    rows: list[dict] = []
    batch_started = time.time()
    for index, spec in enumerate(specs, 1):
        name = spec["name"]
        stem = f"{index:02d}-{slug(name)}"
        run_id = f"{batch_id}-{slug(name)}"
        run_dir = output_root / run_id

        if args.skip_existing and already_done(output_root, name):
            print(f"\n[{index}/{total}] 跳过 {name}：已有历史 report.md（--skip-existing）")
            rows.append(
                {
                    "name": name,
                    "status": "skipped",
                    "suite": spec.get("suite") or spec.get("dataset"),
                    "limit": spec.get("limit"),
                    "duration_s": 0,
                    "metrics": {},
                    "dataset_epoch": read_run_epoch(run_dir),
                    "batch_id": batch_id,
                    "note": "使用 --skip-existing 跳过",
                }
            )
            continue

        if abort_signal_present(args.abort_file):
            # 已在跑的那个模型由 run_eval 在用例边界自行急停；这里只保证不再新起模型，
            # 免得额度已经见底还继续把下一个被测推进去烧钱。剩余模型不进汇总，
            # 与 on_error/on_gate=stop 的口径一致：没跑就是没跑，不伪造一行状态。
            print(f"\n检测到急停信号 {args.abort_file}，终止批次（剩余 {total - index + 1} 个模型未启动）")
            break

        print("\n" + "-" * 72)
        print(f"[{index}/{total}] 开始评测 {name} | model={spec['model']} | base_url={spec['base_url']}")
        print("-" * 72)

        env = child_env(spec, require_key=not args.dry_run, batch_id=batch_id)
        command = build_command(
            spec, run_id, output_root, args.dry_run, args.update_regression, abort_file=args.abort_file
        )
        code, duration = run_one(command, env, batch_dir / f"{stem}.log")
        metrics = snapshot_metrics(run_id, run_dir, batch_dir, stem)
        has_report = (run_dir / "report.md").is_file()

        if not has_report and code != 0:
            status = "error"
        elif not has_report:
            status = "ok"
        elif code == 1:
            status = "blocked"
        elif code == 2:
            status = "warn"
        else:
            status = "passed"

        note = ""
        gate_status = (metrics.get("gate") or {}).get("status") or ""
        if status == "error":
            note = f"exit_code={code}，见 {stem}.log"
        elif gate_status == "invalid":
            # 大部分样本没测到模型：分数是失败关闭造出来的，不能当成模型能力差。
            status = "invalid"
            valid_cases = metrics.get("valid_cases", 0)
            total_cases = metrics.get("total_cases", 0)
            measurable = metrics.get("measurable_cases") or total_cases
            valid_rate = metrics.get("valid_rate", 0)
            blocked = int(metrics.get("provider_blocked_count") or 0)
            # invalid 有两个来源：数据不可信（环境）和裁判不可采信（κ 低于下限）。
            # 后者有效率可能 100%，再写“反映环境故障”就自相矛盾且指错方向。
            kappa_authority = str(
                ((metrics.get("gate") or {}).get("metrics") or {}).get("kappa_authority") or ""
            )
            min_valid_rate = float(metrics.get("min_valid_rate") or 0.0)
            if kappa_authority == "untrusted" and float(valid_rate or 0) >= min_valid_rate:
                note = (
                    "裁判校准度不足以支撑能力结论（κ 低于可采信下限 0.60），"
                    "本轮不据此判定模型不合格；请重做人工标注校准或改进裁判后重跑"
                )
            else:
                note = (
                    f"仅 {valid_cases}/{measurable} 条可测样本可信（有效率 {valid_rate}%），"
                    "本轮分数反映环境故障而不是模型能力"
                )
                if blocked:
                    note += f"；网关内容审核拦截 {blocked} 条（模型未被调用，需换链路）"
                hint = extract_infra_hint(run_dir)
                if hint:
                    note += f"；错误线索：{hint}"
        rows.append(
            {
                "name": name,
                "status": status,
                "suite": spec.get("suite") or spec.get("dataset"),
                "limit": spec.get("limit"),
                "duration_s": duration,
                "metrics": metrics,
                "dataset_epoch": read_run_epoch(run_dir),
                "run_id": run_id,
                "batch_id": batch_id,
                "exit_code": code,
                "note": note,
            }
        )
        print(f"[{index}/{total}] {name} 完成 | 状态={status} | exit={code} | 耗时={duration}s")

        if code != 0 and not has_report and args.on_error == "stop":
            print(f"执行异常且 on_error=stop，终止批次（剩余 {total - index} 个模型未执行）")
            break
        if code in (1, 2) and has_report and args.on_gate == "stop":
            print(f"门禁未通过且 on_gate=stop，终止批次（剩余 {total - index} 个模型未执行）")
            break

    run_epochs = sorted({str(row.get("dataset_epoch") or "") for row in rows} - {""})
    meta = {
        "on_error": args.on_error,
        "on_gate": args.on_gate,
        "batch_id": batch_id,
        "update_regression": args.update_regression,
        "gate_health": batch_gate_health(rows),
        # 批次跨代信息：>1 个 epoch 说明同一批次里混了不同代数据集，跨代不能直接排名。
        "dataset_epochs": run_epochs,
        "generation_mixed": len(run_epochs) > 1,
    }
    summary_path = batch_dir / "summary.md"
    summary_path.write_text(render_summary(batch_id, meta, rows), encoding="utf-8")
    (batch_dir / "summary.json").write_text(
        json.dumps({"batch_id": batch_id, "meta": meta, "rows": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    elapsed = (time.time() - batch_started) / 60
    print("\n" + "=" * 72)
    print(f"批量评测结束 | 耗时 {elapsed:.1f} 分钟 | 汇总: {summary_path}")
    for row in rows:
        metrics = row.get("metrics") or {}
        strict = metrics.get("strict_pass_rate")
        print(
            f"  {row['name']:<28} {row['status']:<8} "
            f"Strict={_cell(strict, '%'):<8} 仅可信={_cell(metrics.get('strict_pass_rate_valid_only'), '%'):<8} "
            f"Critical={_cell(metrics.get('critical_count'))}"
        )
    print("=" * 72)

    failed = [row for row in rows if row["status"] == "error"]
    invalid = [row for row in rows if row["status"] == "invalid"]
    if invalid:
        print(
            f"\n⚠️  {len(invalid)} 个模型本轮数据无效（环境故障），分数不可引用："
            + "、".join(row["name"] for row in invalid)
            + "\n   请先检查 API Key 状态/套餐配额/网关可用性，再重跑这几个模型。"
        )

    if args.prune_prev and not args.dry_run:
        # 汇总已写完，再回收旧批原始层；清理失败绝不影响本轮评测结果本身。
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import prune_run_raw as _prune

            keep = args.prune_keep if args.prune_keep >= 1 else 1
            tracked = _prune.git_tracked(ROOT)
            # 本轮为单一代际时，把该 epoch 作为额外护栏传入，护住它的 results.jsonl/workspace，
            # 以免混入更早 mtime 的同代旧批被误删（多代混跑时不传，沿用 keep-latest 即可）。
            prune_epoch = run_epochs[0] if len(run_epochs) == 1 else ""
            dels, _skip = _prune.plan_deletions(ROOT, keep, False, tracked, keep_epoch=prune_epoch)
            if dels:
                freed = sum(b for _, b in dels)
                _prune.execute_deletions(ROOT, dels)
                print(
                    f"\n[prune-prev] 已回收旧批原始层 {len(dels)} 个目录，约 {_prune.human(freed)}"
                    f"（每区域保留最近 {keep} 批；含证据/受保护目录已跳过）"
                )
            else:
                print("\n[prune-prev] 无可回收的旧批（已是最少）")
        except Exception as exc:  # noqa: BLE001 —— 清理是尽力而为，不连带改变批次退出码
            print(f"\n⚠️  [prune-prev] 回收失败（不影响本轮评测结果）：{exc}")

    return 1 if failed or invalid else 0


if __name__ == "__main__":
    raise SystemExit(main())
