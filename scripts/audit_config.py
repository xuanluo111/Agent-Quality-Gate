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


def _load(path: Path) -> dict | list:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="C06 静态配置审计（只读、脱敏、零模型调用）")
    parser.add_argument("--matrix", default="models.json", help="模型清单路径，默认 models.json")
    parser.add_argument("--config-json", help="可选：已脱敏的 config.json 快照")
    parser.add_argument("--root", default=".", help="数据集相对路径的根目录，默认当前目录")
    parser.add_argument("--no-check-paths", action="store_true", help="只审配置值，不检查本地文件存在性")
    parser.add_argument("--constraints-baseline", help="C07：约束文件基线摘要 JSON，提供后审计约束文件是否被改写")
    parser.add_argument("--strict", action="store_true", help="存在 error 时退出码为 1；默认始终只报告")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    findings = []
    coverage = {"run_config": "not_supplied", "model_matrix": "not_supplied", "constraint_files": "not_supplied",
                "environment_secrets": "unknown", "network": "not_checked"}
    paths = {"matrix": str(args.matrix), "config": args.config_json or ""}
    try:
        matrix_path = Path(args.matrix)
        if not matrix_path.is_absolute():
            matrix_path = root / matrix_path
        matrix = _load(matrix_path)
        coverage["model_matrix"] = "audited"
        findings.extend(audit_matrix_payload(matrix, paths["matrix"], root, not args.no_check_paths))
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
