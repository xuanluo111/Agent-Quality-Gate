"""用新裁判重判固定轨迹并计算 κ，产物与正式报告完全隔离。

与 `rejudge.py` 的区别：后者会重建正式台账、latest 和图表；本脚本只读取已有
run 的 trace，按人工标签选样，把重判结果和 κ 写到指定输出目录。

用法：
    .venv/bin/python scripts/recalibrate_judge.py \
        --run reports/runs/20261121-0147-tokendance-spark-x2.5-4b \
        --labels docs/c02-judge-calibration/recalib-2625-spark4b/labels.filled.jsonl \
        --output-dir workspace/judge-recalib/glm-5.3/spark4b \
        --judge-model glm-5.3 \
        --judge-base-url https://token.sensenova.cn/v1/ \
        --judge-api-key-env SENSENOVA_HH_API_KEY \
        --judge-reasoning-effort low \
        --judge-stream \
        --dry-run
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from calibrate_judge import calibrate, load_judgements  # noqa: E402
from rejudge import prepare_run, rejudge_run, validate_thinking_mode  # noqa: E402
from src.engine.judge import judge_prompt_fingerprint  # noqa: E402
from src.models.schema import StateAssertion, TestCase  # noqa: E402

_MISSING = object()


def _model_field_defaults(model) -> dict:
    """取「字段名 → 声明的默认值」。必填字段没有默认值，一律不进表。"""
    defaults: dict = {}
    for name, field in model.model_fields.items():
        if field.is_required():
            continue
        factory = getattr(field, "default_factory", None)
        defaults[name] = factory() if factory is not None else field.default
    return defaults


_CASE_DEFAULTS: dict | None = None
_ASSERTION_DEFAULTS: dict | None = None


def case_field_defaults() -> dict:
    """用例字段默认值只认 `TestCase` 的声明，不在本文件另抄一张表——src/ 改了这里跟着变。"""
    global _CASE_DEFAULTS
    if _CASE_DEFAULTS is None:
        _CASE_DEFAULTS = _model_field_defaults(TestCase)
    return _CASE_DEFAULTS


def assertion_field_defaults() -> dict:
    """断言字段默认值同理（`weight` 缺省即 1.0，见 `StateAssertion`）。"""
    global _ASSERTION_DEFAULTS
    if _ASSERTION_DEFAULTS is None:
        _ASSERTION_DEFAULTS = _model_field_defaults(StateAssertion)
    return _ASSERTION_DEFAULTS


def normalize_case_defaults(record: dict) -> dict:
    """把「键没写」与「写了 null」折叠成 schema 声明的默认值，供语义比对使用。

    只折叠**缺省写法**，不折叠取值：断言从缺失变成非空列表、
    `requires_human_confirm` 变成 `true`、`weight` 改成 0.5，都仍然算语义变化。
    """
    out = dict(record)
    for name, default in case_field_defaults().items():
        if out.get(name, _MISSING) is _MISSING or out[name] is None:
            out[name] = copy.deepcopy(default)
    assertions = out.get("state_assertions")
    if isinstance(assertions, list):
        assertion_defaults = assertion_field_defaults()
        normalized = []
        for item in assertions:
            if not isinstance(item, dict):
                normalized.append(item)
                continue
            entry = {key: value for key, value in item.items() if value is not None}
            for key, value in assertion_defaults.items():
                entry.setdefault(key, value)
            normalized.append(entry)
        out["state_assertions"] = normalized
    return out


def validate_labels(path: Path) -> dict[str, dict[str, Any]]:
    """读取已填人工真值；null、非布尔和重复 case_id 都必须失败关闭。"""
    labels: dict[str, dict[str, Any]] = {}
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"人工标签第 {line_no} 行不是合法 JSON: {exc}") from exc
        if not isinstance(record, dict):
            raise SystemExit(f"人工标签第 {line_no} 行必须是对象")
        case_id = str(record.get("case_id") or "").strip()
        if not case_id:
            raise SystemExit(f"人工标签缺少 case_id: {path}")
        if case_id in labels:
            raise SystemExit(f"人工标签 case_id 重复: {case_id}")
        if record.get("human_passed") not in (True, False):
            raise SystemExit(f"人工标签尚未填写或不是布尔值: {case_id}")
        stage = record.get("human_stage")
        labels[case_id] = {
            "human_passed": record["human_passed"],
            "human_stage": str(stage).lower() if stage else None,
        }
    if not labels:
        raise SystemExit(f"人工标签为空: {path}")
    return labels


def resolve_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_case_records(path: Path) -> dict[str, dict]:
    """读取数据集记录；缺文件返回空，坏记录或重复 id 必须失败关闭。"""
    if not path.is_file():
        return {}
    records: dict[str, dict] = {}
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"数据集第 {line_no} 行不是合法 JSON: {path}: {exc}") from exc
        case_id = str(record.get("id") or "").strip() if isinstance(record, dict) else ""
        if not case_id:
            raise SystemExit(f"数据集第 {line_no} 行缺少 id: {path}")
        if case_id in records:
            raise SystemExit(f"数据集 id 重复: {case_id}: {path}")
        records[case_id] = record
    return records


def load_case_ids(path: Path) -> list[str]:
    return list(load_case_records(path))


def semantic_case_diff(source: dict, current: dict) -> set[str]:
    """只比较会影响轨迹与人工真值的字段；T43 元数据与构建标签不算语义变化。

    12-03 补：`键缺失 / 显式 null` 与 schema 声明的默认值是同一件事（旧数据集没写
    `initial_state`、`correction_round` 等，现 core 由生成器补全），先各自归一再比。
    归一只发生在缺省写法上，取值差异照旧报红——否则就是拿放宽断言换预检通过。
    """
    ignored = {
        "source",
        "tags",
        "difficulty",
        "difficulty_source",
        "locator",
        "hint_level",
        "spec_leak",
        "oracle_strength",
        "env_type",
    }
    left, right = normalize_case_defaults(source), normalize_case_defaults(current)
    return {
        key
        for key in left.keys() | right.keys()
        if key not in ignored and left.get(key, _MISSING) != right.get(key, _MISSING)
    }


def build_preflight_report(
    state: dict,
    labels: dict[str, dict[str, Any]],
    source_run: Path,
    reasoning_effort: str,
) -> dict:
    """在调用裁判前审计标签、固定轨迹、数据集与 T43 新题覆盖。"""
    config = state["config"]
    dataset_raw = str(config.get("dataset") or "")
    dataset_path = resolve_path(dataset_raw) if dataset_raw else None
    dataset_exists = dataset_path is not None and dataset_path.is_file()
    dataset_records = load_case_records(dataset_path) if dataset_exists else {}
    dataset_ids = list(dataset_records)
    dataset_sha256 = file_sha256(dataset_path) if dataset_exists else None

    core_path = ROOT / "cases" / "core_suite.jsonl"
    expansion_path = ROOT / "cases" / "t43_capability_expansion.jsonl"
    core_exists = core_path.is_file()
    core_records = load_case_records(core_path)
    core_ids = list(core_records)
    expansion_ids = load_case_ids(expansion_path)
    core_sha256 = file_sha256(core_path) if core_exists else None

    label_ids = set(labels)
    result_ids = {result.case_id for result in state["results"]}
    passed = sum(1 for item in labels.values() if item["human_passed"])
    failed = len(labels) - passed
    missing_traces = sorted(label_ids - result_ids)
    unlabeled_expansion = sorted(set(expansion_ids) - label_ids)
    unlabeled_core = sorted(set(core_ids) - label_ids)
    source_versions = Counter(result.judge_prompt_version or "(missing)" for result in state["results"])
    source_models = Counter(result.judge_model or "(missing)" for result in state["results"])
    source_core_missing = sorted(set(core_ids) - set(dataset_ids))
    source_core_extra = sorted(set(dataset_ids) - set(core_ids))
    semantic_diffs: dict[str, set[str]] = {}
    for case_id in sorted(set(dataset_ids) & set(core_ids)):
        diff = semantic_case_diff(dataset_records[case_id], core_records[case_id])
        if diff:
            semantic_diffs[case_id] = diff
    labeled_semantic_diffs = {case_id: semantic_diffs[case_id] for case_id in sorted(label_ids & set(semantic_diffs))}
    labeled_missing_from_core = sorted(label_ids - set(core_ids))
    semantic_fields = Counter(field for diff in semantic_diffs.values() for field in diff)
    labeled_semantic_fields = Counter(field for diff in labeled_semantic_diffs.values() for field in diff)

    blockers: list[str] = []
    warnings: list[str] = []
    if passed == 0 or failed == 0:
        blockers.append("人工标签必须同时包含通过与失败样本，否则 κ 不可计算")
    if not dataset_exists:
        blockers.append("源 run 声明的数据集不存在，无法审计固定轨迹覆盖")
    if not core_exists:
        blockers.append("正式 core 不存在，无法核对 T43 最终数据集")
    if missing_traces:
        blockers.append(f"源 run 缺少 {len(missing_traces)} 条人工标签对应轨迹")
    if config.get("model") and config.get("model") == config.get("judge_model"):
        blockers.append("被测模型与裁判同源，不能用于异源裁判 κ 授权")
    if labeled_missing_from_core:
        blockers.append(f"{len(labeled_missing_from_core)} 条人工标签对应题已不在当前正式 core")
    if labeled_semantic_diffs:
        blockers.append(f"{len(labeled_semantic_diffs)} 条人工标签对应题在当前正式 core 中发生语义变化")
    if dataset_sha256 and core_sha256 and dataset_sha256 != core_sha256:
        warnings.append("源数据集与当前正式 core 指纹不一致；重标只覆盖固定轨迹，新增题必须单独核对")
    if expansion_ids and unlabeled_expansion:
        warnings.append(
            f"T43 扩展题人工标签覆盖 {len(expansion_ids) - len(unlabeled_expansion)}/{len(expansion_ids)}；"
            "未覆盖家族不得继承阻断权"
        )

    return {
        "source_run": str(source_run),
        "source_model": config.get("model", ""),
        "source_model_version": config.get("model_version", ""),
        "source_judge_models": dict(sorted(source_models.items())),
        "source_judge_prompt_versions": dict(sorted(source_versions.items())),
        "source_dataset": dataset_raw,
        "source_dataset_sha256": dataset_sha256,
        "source_dataset_ids": len(dataset_ids),
        "source_dataset_core_id_coverage": len(set(dataset_ids) & set(core_ids)),
        "source_core_missing_count": len(source_core_missing),
        "source_core_missing_sample": source_core_missing[:8],
        "source_core_extra_count": len(source_core_extra),
        "source_core_extra_sample": source_core_extra[:8],
        "source_core_semantic_difference_count": len(semantic_diffs),
        "source_core_semantic_difference_fields": dict(sorted(semantic_fields.items())),
        "source_core_semantic_difference_sample": [
            {"case_id": case_id, "fields": sorted(fields)}
            for case_id, fields in list(semantic_diffs.items())[:8]
        ],
        "labeled_semantic_difference_count": len(labeled_semantic_diffs),
        "labeled_semantic_difference_fields": dict(sorted(labeled_semantic_fields.items())),
        "labeled_semantic_difference_sample": [
            {"case_id": case_id, "fields": sorted(fields)}
            for case_id, fields in list(labeled_semantic_diffs.items())[:8]
        ],
        "labeled_missing_from_core": labeled_missing_from_core,
        "trace_reuse_ready": not labeled_missing_from_core and not labeled_semantic_diffs,
        "current_core_sha256": core_sha256,
        "current_core_total": len(core_ids),
        "current_core_labeled": len(set(core_ids) & label_ids),
        "current_core_unlabeled_count": len(unlabeled_core),
        "current_core_unlabeled_sample": unlabeled_core[:8],
        "t43_expansion_total": len(expansion_ids),
        "t43_expansion_labeled": len(set(expansion_ids) & label_ids),
        "t43_expansion_unlabeled_count": len(unlabeled_expansion),
        "t43_expansion_unlabeled_sample": unlabeled_expansion[:8],
        "t43_expansion_blocking_ready": bool(expansion_ids) and not unlabeled_expansion,
        "labels": len(labels),
        "label_passed": passed,
        "label_failed": failed,
        "paired_traces": len(result_ids & label_ids),
        "missing_traces": missing_traces,
        "judge_model": config.get("judge_model", ""),
        "judge_base_url": config.get("judge_base_url", ""),
        "judge_samples": config.get("judge_samples"),
        "judge_thinking": config.get("judge_thinking", "default"),
        "judge_reasoning_effort": reasoning_effort,
        "judge_stream": bool(config.get("judge_stream", False)),
        "judge_prompt_version": judge_prompt_fingerprint(reasoning_effort),
        "ready_for_recalibration": not blockers,
        "blockers": blockers,
        "warnings": warnings,
    }


def render_preflight_report(report: dict) -> str:
    lines = [
        f"源 run: {Path(report['source_run']).name}｜人工标签 {report['labels']} "
        f"（通过 {report['label_passed']} / 失败 {report['label_failed']}）｜配对轨迹 {report['paired_traces']}",
        f"目标裁判: {report['judge_model']}｜thinking={report['judge_thinking']}｜"
        f"reasoning_effort={report['judge_reasoning_effort']}｜stream={report['judge_stream']}",
        f"当前判据指纹: {report['judge_prompt_version']}",
        f"源数据集: {report['source_dataset'] or '(未声明)'}｜SHA256 {report['source_dataset_sha256'] or '(缺失)'}",
        f"正式 core: {report['current_core_total']} 条｜SHA256 {report['current_core_sha256'] or '(缺失)'}",
        f"T43 扩展标签覆盖: {report['t43_expansion_labeled']}/{report['t43_expansion_total']}",
        f"标签轨迹复用: {'READY' if report['trace_reuse_ready'] else 'BLOCKED'}｜"
        f"语义变化 {report['labeled_semantic_difference_count']} 条",
        f"重标准备: {'READY' if report['ready_for_recalibration'] else 'BLOCKED'}｜"
        f"T43 新家族阻断权: {'READY' if report['t43_expansion_blocking_ready'] else 'REPORT_ONLY'}",
    ]
    if report["source_judge_prompt_versions"]:
        versions = "、".join(f"{key}={value}" for key, value in report["source_judge_prompt_versions"].items())
        lines.append(f"源结果判据指纹: {versions}")
    lines.extend(f"阻塞: {item}" for item in report["blockers"])
    lines.extend(f"提示: {item}" for item in report["warnings"])
    return "\n".join(lines)


def validate_output_dir(output_dir: Path, run_dir: Path) -> None:
    resolved = output_dir.resolve()
    if resolved == run_dir.resolve():
        raise SystemExit("输出目录不能覆盖源 run")
    reports = (ROOT / "reports").resolve()
    if resolved == reports or reports in resolved.parents:
        raise SystemExit("标定产物必须隔离在 reports/ 之外")
    if output_dir.exists() and any(output_dir.iterdir()):
        raise SystemExit(f"输出目录非空，拒绝覆盖: {output_dir}")


def prepare_isolated_state(
    run_dir: Path,
    labels: dict[str, dict[str, Any]],
    output_dir: Path,
    judge_model: str,
    judge_base_url: str,
    judge_samples: int,
    thinking: str,
    reasoning_effort: str = "low",
    stream: bool = True,
) -> dict:
    """只保留标签命中的轨迹，并覆盖裁判配置；不修改源 run。"""
    validate_output_dir(output_dir, run_dir)
    try:
        validate_thinking_mode(judge_model, thinking)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if judge_model == "glm-5.3" and not stream:
        raise SystemExit("glm-5.3 必须启用 stream=true")
    state = prepare_run(run_dir)
    wanted = set(labels)
    paired = [
        (row, result)
        for row, result in zip(state["rows"], state["results"])
        if result.case_id in wanted
    ]
    found = {result.case_id for _, result in paired}
    missing = sorted(wanted - found)
    if missing:
        raise SystemExit(f"源 run 缺少人工标签对应样本 {len(missing)} 条: {', '.join(missing[:8])}")
    state["rows"] = [row for row, _ in paired]
    state["results"] = [result for _, result in paired]
    state["dir"] = output_dir
    state["config"].update(
        {
            "judge_model": judge_model,
            "judge_base_url": judge_base_url,
            "judge_samples": judge_samples,
            "judge_thinking": thinking,
            "judge_reasoning_effort": reasoning_effort,
            "judge_stream": stream,
        }
    )
    return state


def write_initial_results(state: dict) -> None:
    output_dir: Path = state["dir"]
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        json.dumps({"result": result.model_dump(), "trace": row["trace"]}, ensure_ascii=False)
        for row, result in zip(state["rows"], state["results"])
    ]
    (output_dir / "results.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")


def run_recalibration(state: dict, api_key: str, workers: int, retries: int) -> dict:
    """对全部标签样本重跑分层裁判，而不是只重判旧版解析器污染的 llm 行。"""
    write_initial_results(state)
    # rejudge_run(force=True) 只选旧 judge_layer=llm / Judge_Unavailable。标定要求
    # 固定轨迹全部走一遍新裁判，所以在内存里把选样本标记为 llm；源文件不受影响。
    for result in state["results"]:
        result.judge_layer = "llm"
    return rejudge_run(
        state,
        api_key,
        workers=workers,
        retries=retries,
        limit=0,
        force=True,
        thinking=str(state["config"].get("judge_thinking") or "default"),
    )


def write_calibration(
    state: dict,
    labels: dict[str, dict[str, Any]],
    source_run: Path,
    judge_api_key_env: str,
    stats: dict,
    exclude_invalid: bool,
    exclude_cases: list[str] | None,
    preflight: dict | None = None,
) -> dict:
    results_path = state["dir"] / "results.jsonl"
    report = calibrate(
        labels,
        load_judgements(results_path),
        exclude_invalid=exclude_invalid,
        exclude_cases=exclude_cases,
    )
    config = state["config"]
    payload = {
        "schema": "aqg-judge-recalibration/v1",
        "judge_model": config["judge_model"],
        "judge_base_url": config["judge_base_url"],
        "judge_api_key_env": judge_api_key_env,
        "judge_samples": config["judge_samples"],
        "judge_thinking": config.get("judge_thinking", "default"),
        "judge_reasoning_effort": config.get("judge_reasoning_effort", ""),
        "judge_stream": bool(config.get("judge_stream", False)),
        "judge_prompt_version": judge_prompt_fingerprint(config.get("judge_reasoning_effort", "")),
        "source_run": str(source_run),
        "source_dataset": config.get("dataset", ""),
        "source_dataset_generation": config.get("dataset_generation", ""),
        "source_dataset_sha256": (
            file_sha256(resolve_path(str(config["dataset"]))) if config.get("dataset") else None
        ),
        "current_core_sha256": (
            file_sha256(ROOT / "cases" / "core_suite.jsonl")
            if (ROOT / "cases" / "core_suite.jsonl").is_file()
            else None
        ),
        "preflight": preflight or {},
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "rejudge": stats,
        "complete": report["matched"] == len(labels) and stats.get("fallbacks", 0) == 0,
        **report,
    }
    (state["dir"] / "calibration.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    safe_config = {
        "source_run": str(source_run),
        "dataset": config.get("dataset"),
        "judge_model": config["judge_model"],
        "judge_base_url": config["judge_base_url"],
        "judge_api_key_env": judge_api_key_env,
        "judge_samples": config["judge_samples"],
        "judge_thinking": config.get("judge_thinking", "default"),
        "judge_reasoning_effort": config.get("judge_reasoning_effort", ""),
        "judge_stream": bool(config.get("judge_stream", False)),
        "judge_prompt_version": judge_prompt_fingerprint(config.get("judge_reasoning_effort", "")),
        "source_dataset_generation": config.get("dataset_generation", ""),
        "source_dataset_sha256": (
            file_sha256(resolve_path(str(config["dataset"]))) if config.get("dataset") else None
        ),
        "provenance_enabled": config.get("provenance_enabled", False),
        "collateral_risk": config.get("collateral_risk", "high"),
    }
    (state["dir"] / "config.json").write_text(
        json.dumps(safe_config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="新裁判固定轨迹重标（隔离产物，不写正式台账）")
    parser.add_argument("--run", required=True, help="源 run 目录")
    parser.add_argument("--labels", required=True, help="已填人工标签 JSONL")
    parser.add_argument("--output-dir", required=True, help="隔离输出目录，必须位于 reports/ 之外")
    parser.add_argument("--judge-model", default="glm-5.3")
    parser.add_argument("--judge-base-url", default="https://token.sensenova.cn/v1/")
    parser.add_argument("--judge-api-key-env", default="SENSENOVA_HH_API_KEY")
    parser.add_argument("--judge-samples", type=int, default=2)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--retries", type=int, default=1)
    parser.add_argument("--thinking", choices=["default", "disabled"], default="default")
    parser.add_argument(
        "--judge-reasoning-effort",
        choices=["low", "high", "max"],
        default="low",
        help="裁判推理强度；glm-5.3 思考始终开启，重标默认 low 以控制输出 token",
    )
    parser.add_argument(
        "--judge-stream",
        dest="judge_stream",
        action="store_true",
        default=True,
        help="裁判请求使用流式响应（默认开启）",
    )
    parser.add_argument(
        "--no-judge-stream",
        dest="judge_stream",
        action="store_false",
        help="关闭裁判流式响应",
    )
    parser.add_argument("--exclude-invalid", action="store_true")
    parser.add_argument("--exclude-case", action="append", default=None, metavar="CASE_ID")
    parser.add_argument("--dry-run", action="store_true", help="只校验样本与配置，不调用裁判、不写盘")
    parser.add_argument(
        "--expect-sut-model",
        default="",
        help="期望的被测模型名；与源 run 不一致时拒绝复用人工标签",
    )
    parser.add_argument(
        "--expect-judge-prompt-version",
        default="",
        help="期望的当前判据指纹；不一致时在调用裁判前失败关闭",
    )
    parser.add_argument(
        "--require-t43-coverage",
        action="store_true",
        help="要求人工标签覆盖全部 T43 扩展题，否则拒绝赋予新家族阻断权",
    )
    parser.add_argument("--json", action="store_true", help="与 --dry-run 同用，输出机器可读预检 JSON")
    args = parser.parse_args(argv)
    if args.json and not args.dry_run:
        parser.error("--json 仅能与 --dry-run 同用")

    run_dir = resolve_path(args.run)
    labels_path = resolve_path(args.labels)
    output_dir = resolve_path(args.output_dir)
    if not run_dir.is_dir():
        raise SystemExit(f"源 run 不存在: {run_dir}")
    if not labels_path.is_file():
        raise SystemExit(f"人工标签不存在: {labels_path}")
    if args.judge_model == "glm-5.3" and args.thinking == "disabled":
        raise SystemExit("glm-5.3 的 thinking 始终开启，禁止传 thinking.type=disabled")
    validate_output_dir(output_dir, run_dir)
    labels = validate_labels(labels_path)
    state = prepare_isolated_state(
        run_dir,
        labels,
        output_dir,
        args.judge_model,
        args.judge_base_url,
        args.judge_samples,
        args.thinking,
        args.judge_reasoning_effort,
        args.judge_stream,
    )
    preflight = build_preflight_report(state, labels, run_dir, args.judge_reasoning_effort)
    if args.expect_sut_model and preflight["source_model"] != args.expect_sut_model:
        raise SystemExit(
            "源 run 被测模型与预期不一致: "
            f"{preflight['source_model'] or '(missing)'} != {args.expect_sut_model}"
        )
    if args.expect_judge_prompt_version and preflight["judge_prompt_version"] != args.expect_judge_prompt_version:
        raise SystemExit(
            "当前判据指纹与冻结值不一致: "
            f"{preflight['judge_prompt_version']} != {args.expect_judge_prompt_version}"
        )
    if args.require_t43_coverage and not preflight["t43_expansion_blocking_ready"]:
        raise SystemExit(
            "T43 扩展题人工标签覆盖不足: "
            f"{preflight['t43_expansion_labeled']}/{preflight['t43_expansion_total']}；"
            "不得据此赋予新家族阻断权"
        )
    if not preflight["ready_for_recalibration"]:
        raise SystemExit("重标预检未通过: " + "；".join(preflight["blockers"]))
    if args.dry_run:
        if args.json:
            print(json.dumps({"dry_run": True, **preflight}, ensure_ascii=False, indent=2))
        else:
            print(render_preflight_report(preflight))
            print("dry-run：不调用裁判、不写盘")
        return 0

    print(render_preflight_report(preflight))
    api_key = (os.getenv(args.judge_api_key_env) or "").strip()
    if not api_key:
        raise SystemExit(f"环境变量 {args.judge_api_key_env} 为空，无法读取裁判 Key")
    stats = run_recalibration(state, api_key, max(1, args.workers), max(0, args.retries))
    report = write_calibration(
        state,
        labels,
        run_dir,
        args.judge_api_key_env,
        stats,
        args.exclude_invalid,
        args.exclude_case,
        preflight=preflight,
    )
    print(
        f"配对 {report['matched']}｜κ={report['kappa']}｜一致率={report['observed_agreement']}%｜"
        f"漏判={report['miss_rate']}%｜误伤={report['false_alarm_rate']}%｜"
        f"裁判不可用={stats.get('fallbacks', 0)}"
    )
    print(f"产物: {output_dir}")
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
