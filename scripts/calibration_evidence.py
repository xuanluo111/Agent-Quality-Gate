"""生成并校验 C02 最小脱敏校准证据。

历史 results/config 只留在本机 reports/runs；随仓库分发的是标签命中的
判定字段投影、原始文件指纹和非敏感配置摘要。--check 不依赖本机历史 run，
因此克隆仓库也能独立复算 κ。

投影源默认取跑批 run 的 results.jsonl；若某条 κ 实际是在重判输出上测得的，
该 spec 用 `source_results_dir` 显式指向重判目录——否则投影的是重判前的旧判定，
`stage_agreement` 与历史明细对不上，--check 会失败关闭而不是放行。
"""

import argparse
import hashlib
import json
import re
from pathlib import Path

if __package__:
    from .calibrate_judge import calibrate, load_judgements, load_labels
else:
    from calibrate_judge import calibrate, load_judgements, load_labels

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE_INDEX = Path("docs/c02-judge-calibration/evidence-index.json")
RESULT_FIELDS = ("case_id", "strict_passed", "failure_stage", "judge_layer", "data_valid")
SAFE_CONFIG_FIELDS = (
    "model", "model_version", "judge_model", "dataset", "dataset_generation", "limit",
    "workers", "mode", "seed", "max_rounds", "token_budget", "max_tokens", "temperature",
    "request_timeout", "case_time_budget", "judge_samples", "jcv_threshold", "strict_baseline",
    "max_high", "min_valid_rate", "judge_kappa", "repeat", "require_stable", "exclude_unknown",
    "require_coverage", "collateral_risk", "provenance_enabled", "max_retries",
    "retry_base_delay", "breaker_threshold", "abort_on_critical", "dry_run",
    "update_regression", "publish",
)
EXPECTED_METRICS = (
    "matched", "labels", "judgements", "excluded_invalid_count", "confusion",
    "observed_agreement", "miss_rate", "false_alarm_rate", "kappa", "stage_agreement",
)
MODEL_SPECS = (
    {
        "sut_model": "qwen4-max-preview",
        "run_id": "20261118-131428-qwen4-max-preview",
        "source_batch": "20261118-131428",
        "labels_path": "docs/c02-judge-calibration/recalib-2618-qwen/labels.batch1.jsonl",
        "detail_file": "docs/c02-judge-calibration/recalib-2618-qwen/kappa-glm-5.3-flash-x-qwen4.json",
        "results_path": "docs/c02-judge-calibration/recalib-2618-qwen/results.calibration.jsonl",
    },
    # deepseek 已就地换到新代（κ 0.9／n=40）：旧条目存的是被取代的 1.0，
    # 与 calibration.json 的现役声明对不上，而本索引只装「当前权威 κ 的可复算证据」；
    # 旧值作为历史事实留在 calibration.json 的 history[].legacy，不在这里兼作基线。
    {
        "sut_model": "deepseek-flash",
        "run_id": "t43new-core3/t43new-core3-20261203-2117-deepseek-flash",
        "source_batch": "t43new-core3-20261203-2117",
        "source_results_dir": "docs/c02-judge-calibration/recalib-glm53-1204/recal-out-40v2",
        "labels_path": "docs/c02-judge-calibration/recalib-glm53-1204/labels.filled.jsonl",
        "detail_file": "docs/c02-judge-calibration/recalib-glm53-1204/recal-out-40v2/calibration.json",
        "results_path": "docs/c02-judge-calibration/recalib-glm53-1204/results.calibration.jsonl",
    },
    {
        "sut_model": "sensenova-6.8-flash",
        "run_id": "t43new-core3/t43new-core3-20261203-2117-sensenova-6.8-flash",
        "source_batch": "t43new-core3-20261203-2117",
        "source_results_dir": "docs/c02-judge-calibration/recalib-glm53-1204-sensenova/recal-out-v2",
        "labels_path": "docs/c02-judge-calibration/recalib-glm53-1204-sensenova/labels.blind.jsonl",
        "detail_file": "docs/c02-judge-calibration/recalib-glm53-1204-sensenova/recal-out-v2/calibration.json",
        "results_path": "docs/c02-judge-calibration/recalib-glm53-1204-sensenova/results.calibration.jsonl",
    },
    {
        "sut_model": "MiniMax-M4",
        "run_id": "t43new-core3/t43-m4-20261204-1053-MiniMax-M4",
        "source_batch": "t43-m4-20261204-1053",
        "source_results_dir": "docs/c02-judge-calibration/recalib-glm53-1204-m4/recal-out",
        "labels_path": "docs/c02-judge-calibration/recalib-glm53-1204-m4/labels.blind.jsonl",
        "detail_file": "docs/c02-judge-calibration/recalib-glm53-1204-m4/recal-out/calibration.json",
        "results_path": "docs/c02-judge-calibration/recalib-glm53-1204-m4/results.calibration.jsonl",
    },
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_number} 不是合法 JSON") from exc
        if not isinstance(row, dict):
            raise ValueError(f"{path}:{line_number} 必须是对象")
        rows.append(row)
    return rows


def _unique_results(rows: list[dict], source: str) -> dict[str, dict]:
    indexed = {}
    for row in rows:
        payload = row.get("result") if isinstance(row.get("result"), dict) else row
        case_id = payload.get("case_id")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError(f"{source} 含非法 case_id")
        if case_id in indexed:
            raise ValueError(f"{source} 含重复 case_id: {case_id}")
        indexed[case_id] = payload
    return indexed


def project_result(payload: dict) -> dict:
    """只保留 calibrate_judge 实际消费的判定字段，其余原文一律不落盘。"""
    projected = {}
    for field in RESULT_FIELDS:
        if field not in payload:
            raise ValueError(f"判定记录缺少字段: {field}")
        projected[field] = payload[field]
    if not isinstance(projected["case_id"], str) or not projected["case_id"]:
        raise ValueError("case_id 必须是非空字符串")
    if not isinstance(projected["strict_passed"], bool):
        raise ValueError("strict_passed 必须是布尔值")
    if not isinstance(projected["data_valid"], bool):
        raise ValueError("data_valid 必须是布尔值")
    if projected["failure_stage"] is not None and not isinstance(projected["failure_stage"], str):
        raise ValueError("failure_stage 必须是字符串或 null")
    if not isinstance(projected["judge_layer"], str):
        raise ValueError("judge_layer 必须是字符串")
    return projected


def _safe_config(config: dict) -> dict:
    missing = [field for field in SAFE_CONFIG_FIELDS if field not in config]
    if missing:
        raise ValueError(f"config 缺少非敏感字段: {', '.join(missing)}")
    return {field: config[field] for field in SAFE_CONFIG_FIELDS}


def _metrics(report: dict) -> dict:
    return {field: report[field] for field in EXPECTED_METRICS}


def build_evidence(root: Path) -> dict:
    """从本机历史 run 生成证据；只写 docs，不写 reports。"""
    models = []
    for spec in MODEL_SPECS:
        labels_path = root / spec["labels_path"]
        labels = _unique_results(_read_jsonl(labels_path), str(labels_path))
        # 重判输出的 results.jsonl 被 .gitignore 排除，只作本机取证源；
        # 入库的是它投影出的 results_path，故 --check 不依赖该文件存在。
        if "source_results_dir" in spec:
            source_results = _repo_path(
                root, spec["source_results_dir"], "docs/c02-judge-calibration/") / "results.jsonl"
        else:
            source_results = root / "reports" / "runs" / spec["run_id"] / "results.jsonl"
        source_rows = _read_jsonl(source_results)
        source_index = _unique_results(source_rows, str(source_results))
        missing = sorted(set(labels) - set(source_index))
        if missing:
            raise ValueError(f"{spec['run_id']} 缺少标签对应结果: {', '.join(missing)}")
        projected = [project_result(source_index[case_id]) for case_id in labels]
        results_path = root / spec["results_path"]
        results_path.parent.mkdir(parents=True, exist_ok=True)
        results_path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in projected), encoding="utf-8"
        )

        source_config = root / "reports" / "runs" / spec["run_id"] / "config.json"
        config_bytes = source_config.read_bytes()
        config = json.loads(config_bytes)
        detail_path = root / spec["detail_file"]
        detail_bytes = detail_path.read_bytes()
        detail = json.loads(detail_bytes)
        report = calibrate(load_labels(labels_path), load_judgements(results_path), exclude_invalid=True)
        models.append({
            "sut_model": spec["sut_model"],
            "run_id": spec["run_id"],
            "labels_path": spec["labels_path"],
            "labels_sha256": _sha256(labels_path.read_bytes()),
            "source_results_path": source_results.relative_to(root).as_posix(),
            "source_results_sha256": _sha256(source_results.read_bytes()),
            "source_rows": len(source_rows),
            "results_path": spec["results_path"],
            "results_sha256": _sha256(results_path.read_bytes()),
            "result_rows": len(projected),
            "source_config_path": source_config.relative_to(root).as_posix(),
            "config_sha256": _sha256(config_bytes),
            "config_safe": _safe_config(config),
            "detail_file": spec["detail_file"],
            "detail_sha256": _sha256(detail_bytes),
            "expected_calibration": _metrics(report),
        })
    return {
        "schema": "aqg-calibration-evidence/v1",
        "source_batch": sorted({spec["source_batch"] for spec in MODEL_SPECS}),
        "selection": "仅保留 labels 命中的判定字段；原始 answers/trace/evidence 不分发",
        "result_fields": list(RESULT_FIELDS),
        "models": models,
    }


def write_evidence(root: Path) -> dict:
    manifest = build_evidence(root)
    target = root / EVIDENCE_INDEX
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def _repo_path(root: Path, value: str, prefix: str | tuple[str, ...]) -> Path:
    path = Path(value)
    prefixes = (prefix,) if isinstance(prefix, str) else tuple(prefix)
    if path.is_absolute() or ".." in path.parts or not value.startswith(prefixes):
        raise ValueError(f"证据路径必须位于 {' 或 '.join(prefixes)}: {value}")
    return root / path


def _check_hash(path: Path, expected: str, label: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError(f"{label} 不是 SHA256")
    if not path.is_file() or _sha256(path.read_bytes()) != expected:
        raise ValueError(f"{label} 与文件内容不一致")


def validate_evidence(root: Path) -> list[str]:
    """克隆场景校验：只读仓库内证据，不依赖本机 reports/runs。"""
    manifest_path = root / EVIDENCE_INDEX
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != "aqg-calibration-evidence/v1":
        raise ValueError("证据索引 schema 不支持")
    if manifest.get("result_fields") != list(RESULT_FIELDS):
        raise ValueError("证据字段契约发生变化")
    models = manifest.get("models")
    if not isinstance(models, list) or len(models) != len(MODEL_SPECS):
        raise ValueError("证据索引模型数不完整")
    summaries = []
    seen = set()
    for model in models:
        run_id = model.get("run_id")
        if run_id in seen:
            raise ValueError(f"证据索引重复 run: {run_id}")
        seen.add(run_id)
        labels_path = _repo_path(root, model["labels_path"], "docs/c02-judge-calibration/")
        results_path = _repo_path(root, model["results_path"], "docs/c02-judge-calibration/")
        detail_path = _repo_path(root, model["detail_file"], "docs/c02-judge-calibration/")
        _check_hash(labels_path, model["labels_sha256"], "labels")
        _check_hash(results_path, model["results_sha256"], "results")
        _check_hash(detail_path, model["detail_sha256"], "detail")
        if not re.fullmatch(r"[0-9a-f]{64}", model.get("config_sha256", "")):
            raise ValueError("config_sha256 不是 SHA256")
        if set(model.get("config_safe", {})) != set(SAFE_CONFIG_FIELDS):
            raise ValueError("config_safe 字段白名单发生变化")
        if model.get("source_rows", 0) < model.get("result_rows", 0):
            raise ValueError("source_rows 小于 result_rows")
        _repo_path(root, model["source_results_path"],
                   ("reports/runs/", "docs/c02-judge-calibration/"))
        _repo_path(root, model["source_config_path"], "reports/runs/")

        rows = _read_jsonl(results_path)
        if len(rows) != model["result_rows"]:
            raise ValueError("result_rows 与证据行数不一致")
        if any(set(row) != set(RESULT_FIELDS) for row in rows):
            raise ValueError("脱敏结果含白名单外字段")
        projected = _unique_results(rows, str(results_path))
        labels = load_labels(labels_path)
        if set(projected) != set(labels):
            raise ValueError("脱敏结果与标签 case_id 集合不一致")
        report = calibrate(labels, load_judgements(results_path), exclude_invalid=True)
        if _metrics(report) != model["expected_calibration"]:
            raise ValueError(f"{run_id} 复算指标与索引不一致")
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        for field in ("matched", "confusion", "observed_agreement", "kappa", "stage_agreement"):
            if detail[field] != report[field]:
                raise ValueError(f"{run_id} 与历史 kappa 明细不一致: {field}")
        summaries.append(f"{model['sut_model']} κ={report['kappa']} n={report['matched']}")
    return summaries


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成或校验 C02 最小脱敏校准证据")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="从本机历史 run 生成 docs 证据")
    mode.add_argument("--check", action="store_true", help="只校验仓库内证据（克隆可运行）")
    args = parser.parse_args(argv)
    try:
        if args.write:
            manifest = write_evidence(ROOT)
            print(f"已生成 {EVIDENCE_INDEX}（{len(manifest['models'])} 个模型）")
        else:
            for summary in validate_evidence(ROOT):
                print(summary)
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"证据校验失败: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
