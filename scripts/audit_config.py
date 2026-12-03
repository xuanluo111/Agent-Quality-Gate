#!/usr/bin/env python3
"""C06 静态配置审计：只读 stdout 输出，不写文件、不联网、不读取密钥值。"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.engine.config_audit import (  # noqa: E402
    audit_config_values,
    audit_constraint_files,
    audit_exit_code,
    audit_matrix_payload,
    build_audit_report,
    dumps_report,
)
from src.engine.dataset import CORPUS_PATH, dataset_sha256  # noqa: E402
from src.engine.judge import judge_prompt_fingerprint  # noqa: E402
from src.engine.lineage import dataset_epoch  # noqa: E402


def _load(path: Path) -> dict | list:
    return json.loads(path.read_text(encoding="utf-8"))


def _current_epoch(root: Path) -> str:
    """当前判据代际：正式 core 语料的 SHA256 前 16 位。语料缺失时返回空串（=未知代）。"""
    try:
        return dataset_epoch(dataset_sha256(root / CORPUS_PATH))
    except (OSError, UnicodeError):
        return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="C06 静态配置审计（只读、脱敏、零模型调用）")
    parser.add_argument("--matrix", default="models.json", help="模型清单路径，默认 models.json")
    parser.add_argument("--config-json", help="可选：已脱敏的 config.json 快照")
    parser.add_argument("--root", default=".", help="数据集相对路径的根目录，默认当前目录")
    parser.add_argument("--no-check-paths", action="store_true", help="只审配置值，不检查本地文件存在性")
    parser.add_argument("--calibration", default="docs/c02-judge-calibration/calibration.json",
                        help="C06 κ 出处核对：标定产物路径，默认 docs/c02-judge-calibration/calibration.json")
    parser.add_argument("--no-calibration", action="store_true",
                        help="跳过 judge_kappa 的出处与代际绑定核对（κ 权限表不可用时）")
    parser.add_argument("--constraints-baseline", help="C07：约束文件基线摘要 JSON，提供后审计约束文件是否被改写")
    parser.add_argument("--strict", action="store_true", help="存在 error 时退出码为 1；默认始终只报告")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    findings = []
    coverage = {"run_config": "not_supplied", "model_matrix": "not_supplied", "constraint_files": "not_supplied",
                "environment_secrets": "unknown", "network": "not_checked", "kappa_calibration": "not_supplied"}
    paths = {"matrix": str(args.matrix), "config": args.config_json or ""}

    calibration = None
    current_epoch = ""
    current_fingerprint = ""
    if not args.no_calibration:
        calibration_path = Path(args.calibration)
        if not calibration_path.is_absolute():
            calibration_path = root / calibration_path
        try:
            payload = _load(calibration_path)
            if isinstance(payload, dict):
                calibration = payload
                coverage["kappa_calibration"] = "audited"
                current_epoch = _current_epoch(root)
                # run_batch/RunConfig 目前不暴露 judge_reasoning_effort，矩阵路径的实际运行值
                # 就是 run_eval 构造 LayeredJudge 时的默认空串；这里必须与那条路径同源，
                # 否则 KAPPA_STALE_FINGERPRINT 在 CLI 上永远不可达。将来若支持逐模型配置，
                # 须改成在矩阵合并后逐条目计算，不能继续用一个全局默认值。
                current_fingerprint = judge_prompt_fingerprint()
        except (OSError, UnicodeError, json.JSONDecodeError):
            # 标定产物读不进就退回不核对：宁缺勿假——没有对照就不许宣称 κ 仍适用。
            coverage["kappa_calibration"] = "read_failed"
    try:
        matrix_path = Path(args.matrix)
        if not matrix_path.is_absolute():
            matrix_path = root / matrix_path
        matrix = _load(matrix_path)
        coverage["model_matrix"] = "audited"
        findings.extend(audit_matrix_payload(matrix, paths["matrix"], root, not args.no_check_paths,
                                             calibration=calibration, current_epoch=current_epoch,
                                             current_fingerprint=current_fingerprint))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        # 不回显文件内容，异常文案只含路径和解析位置。
        findings.append({"severity": "error", "code": "MATRIX_READ_FAILED",
                         "message": f"无法读取模型清单（{type(exc).__name__}）", "subject": paths["matrix"],
                         "sourceRefs": [paths["matrix"]], "confidence": "high"})
    if args.config_json:
        try:
            config = _load(Path(args.config_json))
            if not isinstance(config, dict):
                raise ValueError("config snapshot must be an object")
            coverage["run_config"] = "audited"
            findings.extend(audit_config_values(config, args.config_json, root, not args.no_check_paths))
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            findings.append({"severity": "error", "code": "CONFIG_READ_FAILED",
                             "message": "无法读取 config.json 快照或顶层不是对象", "subject": args.config_json,
                             "sourceRefs": [args.config_json], "confidence": "high"})
    if args.constraints_baseline:
        baseline_path = Path(args.constraints_baseline)
        if not baseline_path.is_absolute():
            baseline_path = root / baseline_path
        try:
            baseline = _load(baseline_path)
            if not isinstance(baseline, dict):
                raise ValueError("constraint baseline must be an object")
            coverage["constraint_files"] = "audited"
            findings.extend(audit_constraint_files(root, baseline))
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            # 基线读不进即失败关闭：无对照就不许宣称约束文件未被改写。
            findings.append({"severity": "error", "code": "CONSTRAINT_BASELINE_READ_FAILED",
                             "message": "无法读取约束文件基线摘要或顶层不是对象", "subject": args.constraints_baseline,
                             "sourceRefs": [args.constraints_baseline], "confidence": "high"})
    report = build_audit_report(findings, coverage)
    print(dumps_report(report), end="")
    return audit_exit_code(report, args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
