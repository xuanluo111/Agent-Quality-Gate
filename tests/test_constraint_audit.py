"""C07 约束文件自身进审计：门禁口径依赖的文件被改写即失败关闭（加严、只读、零模型）。

审计对象是「约束文件」本身（模型清单、数据集 manifest、依赖锁），而非其配置值。
以记录过的基线摘要为对照：摘要漂移 → CONFIG_WRITE_DETECTED，升级为 error 并置
disposition=escalated，须人工复核；首次纳入只记录不判定；缺文件／不可读失败关闭。
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from src.engine.config_audit import (
    CONFIG_WRITE_CODE,
    CONSTRAINT_FILES,
    audit_constraint_files,
    audit_exit_code,
    build_audit_report,
    dumps_report,
)


def codes(findings):
    return [item["code"] for item in findings]


def digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def write_constraint(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_default_constraint_files_cover_gate_inputs():
    # 约束集合必须涵盖模型清单、数据集 manifest 与依赖锁三类门禁口径来源
    assert "models.json" in CONSTRAINT_FILES
    assert "cases/suite_manifest.json" in CONSTRAINT_FILES
    assert "requirements.lock" in CONSTRAINT_FILES


def test_matching_baseline_has_no_findings(tmp_path):
    target = write_constraint(tmp_path, "models.json", '{"models": []}')
    findings = audit_constraint_files(tmp_path, {"models.json": digest(target)},
                                      constraint_files=("models.json",))
    assert findings == []


def test_digest_drift_is_escalated_error(tmp_path):
    write_constraint(tmp_path, "models.json", '{"models": ["tampered"]}')
    stale = {"models.json": "sha256:" + "0" * 64}
    findings = audit_constraint_files(tmp_path, stale, constraint_files=("models.json",))
    assert codes(findings) == [CONFIG_WRITE_CODE]
    item = findings[0]
    # 加严：改写约束文件必须升到 error 且标 escalated，供 --strict 阻断
    assert item["severity"] == "error"
    assert item["disposition"] == "escalated"
    assert item["confidence"] == "high"
    assert item["sourceRefs"] == ["models.json#"]
    assert item["evidence"]["baseline"] == stale["models.json"]
    assert item["evidence"]["current"] == digest(tmp_path / "models.json")


def test_missing_constraint_file_fails_closed(tmp_path):
    findings = audit_constraint_files(tmp_path, {"models.json": "sha256:" + "1" * 64},
                                      constraint_files=("models.json",))
    assert codes(findings) == ["CONSTRAINT_FILE_MISSING"]
    assert findings[0]["severity"] == "error"


def test_unreadable_constraint_file_fails_closed(tmp_path):
    (tmp_path / "models.json").mkdir()  # 目录占位，read_bytes 触发 IsADirectoryError
    findings = audit_constraint_files(tmp_path, {"models.json": "sha256:" + "1" * 64},
                                      constraint_files=("models.json",))
    assert codes(findings) == ["CONSTRAINT_READ_FAILED"]
    assert findings[0]["severity"] == "error"


def test_first_capture_is_warning_not_error(tmp_path):
    # 基线未记录该文件 → 只登记为纳入，不判定为改写（禁止无对照即阻断）
    write_constraint(tmp_path, "requirements.lock", "pkg==1.0\n")
    findings = audit_constraint_files(tmp_path, {}, constraint_files=("requirements.lock",))
    assert codes(findings) == ["CONSTRAINT_UNPINNED"]
    assert findings[0]["severity"] == "warning"
    assert findings[0]["confidence"] == "unknown"
    assert findings[0]["evidence"]["current"] == digest(tmp_path / "requirements.lock")


def test_multiple_files_reported_in_declared_order(tmp_path):
    write_constraint(tmp_path, "models.json", "a")
    write_constraint(tmp_path, "cases/suite_manifest.json", "b")
    baseline = {"models.json": digest(tmp_path / "models.json"),
                "cases/suite_manifest.json": "sha256:" + "0" * 64}
    findings = audit_constraint_files(tmp_path, baseline, constraint_files=CONSTRAINT_FILES)
    # 声明顺序遍历：models 一致无finding，manifest 漂移记改写，requirements.lock 缺失失败关闭
    assert codes(findings) == [CONFIG_WRITE_CODE, "CONSTRAINT_FILE_MISSING"]


def test_never_writes_or_backfills(tmp_path):
    target = write_constraint(tmp_path, "models.json", "original")
    baseline = {"models.json": "sha256:" + "0" * 64}
    snapshot = dict(baseline)
    audit_constraint_files(tmp_path, baseline, constraint_files=("models.json",))
    # 绝不回填当前摘要冒充基线，也不改动约束文件
    assert baseline == snapshot
    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.iterdir()) == [target]


def test_report_and_strict_block_on_write(tmp_path):
    write_constraint(tmp_path, "models.json", "tampered")
    findings = audit_constraint_files(tmp_path, {"models.json": "sha256:" + "0" * 64},
                                      constraint_files=("models.json",))
    report = build_audit_report(findings, {"constraint_files": "audited"})
    assert report["status"] == "error"
    assert report["summary"]["error"] == 1
    assert audit_exit_code(report) == 0
    assert audit_exit_code(report, strict=True) == 1


def test_digests_only_never_echo_content(tmp_path):
    secret = "sk-super-secret-constraint-content"
    write_constraint(tmp_path, "models.json", secret)
    findings = audit_constraint_files(tmp_path, {"models.json": "sha256:" + "0" * 64},
                                      constraint_files=("models.json",))
    rendered = dumps_report(build_audit_report(findings))
    assert secret not in rendered
    assert CONFIG_WRITE_CODE in rendered


def test_deterministic_same_input_same_output(tmp_path):
    write_constraint(tmp_path, "models.json", "abc")
    baseline = {"models.json": "sha256:" + "0" * 64}
    first = dumps_report(build_audit_report(
        audit_constraint_files(tmp_path, baseline, constraint_files=("models.json",))))
    second = dumps_report(build_audit_report(
        audit_constraint_files(tmp_path, baseline, constraint_files=("models.json",))))
    assert first == second


def test_cli_off_by_default_keeps_coverage_not_supplied(tmp_path):
    matrix = write_constraint(tmp_path, "models.json", json.dumps({"models": []}))
    result = subprocess.run([sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
                             "--matrix", str(matrix), "--no-check-paths"],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["state"]["coverage"]["constraint_files"] == "not_supplied"
    assert CONFIG_WRITE_CODE not in dumps_report(report)


def test_cli_baseline_drift_strict_fails_and_stays_read_only(tmp_path):
    target = write_constraint(tmp_path, "models.json", "current-content")
    baseline = write_constraint(tmp_path, "constraints.json",
                                json.dumps({"models.json": "sha256:" + "0" * 64}))
    before = target.read_bytes()
    command = [sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
               "--matrix", str(target), "--no-check-paths",
               "--constraints-baseline", str(baseline)]
    normal = subprocess.run(command, capture_output=True, text=True, check=False)
    strict = subprocess.run(command + ["--strict"], capture_output=True, text=True, check=False)
    assert normal.returncode == 0 and strict.returncode == 1
    report = json.loads(normal.stdout)
    assert report["state"]["coverage"]["constraint_files"] == "audited"
    assert CONFIG_WRITE_CODE in dumps_report(report)
    assert target.read_bytes() == before


def test_cli_malformed_baseline_fails_closed(tmp_path):
    matrix = write_constraint(tmp_path, "models.json", json.dumps({"models": []}))
    bad = write_constraint(tmp_path, "constraints.json", "not-json")
    result = subprocess.run([sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
                             "--matrix", str(matrix), "--no-check-paths",
                             "--constraints-baseline", str(bad), "--strict"],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["findings"][0]["code"] == "CONSTRAINT_BASELINE_READ_FAILED"
