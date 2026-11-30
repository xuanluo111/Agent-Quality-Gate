import json
import subprocess
import sys
from pathlib import Path

import pytest

from src.config import RunConfig
from src.engine.config_audit import (
    audit_config_values,
    audit_exit_code,
    audit_matrix_payload,
    audit_run_config,
    build_audit_report,
    dumps_report,
)


def valid_config(**overrides):
    values = {
        "model": "sut",
        "base_url": "https://sut.example/v1",
        "api_key": "***",
        "judge_model": "judge",
        "judge_base_url": "https://judge.example/v1",
        "judge_api_key": "***",
        "judge_kappa": 0.85,
        "workers": 2,
        "judge_samples": 2,
        "repeat": 1,
        "limit": 120,
        "min_valid_rate": 90,
        "dry_run": False,
        "agent_trace": "",
        "window": -1,
    }
    values.update(overrides)
    return values


def codes(findings):
    return [item["code"] for item in findings]


def valid_matrix():
    return {
        "defaults": {"base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY"},
        "models": [{"name": "sut", "model": "sut", "judge_model": "judge",
                    "judge_base_url": "https://judge.example/v1", "judge_kappa": 0.85}],
    }


def test_clean_config_has_no_findings_and_evidence_refs():
    findings = audit_config_values(valid_config(), "config.json")
    assert findings == []
    assert audit_run_config(RunConfig(**valid_config()), check_paths=False) == []


def test_missing_endpoint_and_judge_configuration_fail_closed():
    findings = audit_config_values(valid_config(model="", base_url="", api_key="",
                                                 judge_model="", judge_base_url="", judge_api_key=""), "config.json")
    assert codes(findings).count("RUN_ENDPOINT_MISSING") == 3
    assert codes(findings).count("JUDGE_ENDPOINT_MISSING") == 3
    assert all(item["severity"] == "error" and item["confidence"] == "high" for item in findings)
    assert all(item["sourceRefs"] == [f"config.json#/{item['subject']}"] for item in findings)


@pytest.mark.parametrize("value,expected", [
    ("ftp://example/v1", "ENDPOINT_INVALID"),
    ("https://user:secret@example/v1", "ENDPOINT_CREDENTIALS"),
    ("not-a-url", "ENDPOINT_INVALID"),
])
def test_invalid_endpoint_never_echoes_credentials(value, expected):
    findings = audit_config_values(valid_config(base_url=value), "config.json")
    assert expected in codes(findings)
    assert "secret" not in dumps_report(build_audit_report(findings))
    assert "user" not in dumps_report(build_audit_report(findings))


def test_same_source_judge_warns_without_changing_kappa_authority():
    findings = audit_config_values(valid_config(judge_model="sut", judge_base_url="https://sut.example/v1"), "config.json")
    assert codes(findings) == ["JUDGE_SAME_AS_SUT"]
    assert findings[0]["severity"] == "warning"
    assert findings[0]["evidence"] == {"model": "sut", "endpoint": "sut.example"}


@pytest.mark.parametrize("kappa,expected", [
    (None, "KAPPA_UNVERIFIED"), (0.7, "KAPPA_REPORT_ONLY"),
    (0.59, "KAPPA_UNTRUSTED"), (float("nan"), "KAPPA_INVALID"), (1.1, "KAPPA_INVALID"),
])
def test_kappa_reports_existing_authority_without_changing_it(kappa, expected):
    findings = audit_config_values(valid_config(judge_kappa=kappa), "config.json")
    assert expected in codes(findings)
    assert all(item["severity"] != "error" for item in findings if item["code"] != "KAPPA_INVALID")


@pytest.mark.parametrize("field,value", [
    ("workers", 0), ("judge_samples", 0), ("repeat", 0), ("limit", -1),
    ("min_valid_rate", 101), ("workers", True), ("repeat", float("inf")),
])
def test_invalid_numeric_configuration(field, value):
    findings = audit_config_values(valid_config(**{field: value}), "config.json")
    assert "CONFIG_RANGE_INVALID" in codes(findings)
    assert findings[0]["subject"] == field


def test_trace_and_dry_run_do_not_require_sut_credentials():
    assert audit_config_values(valid_config(model="", base_url="", api_key="", agent_trace="trace.jsonl"),
                               "config.json", check_paths=False) == []
    assert audit_config_values(valid_config(model="", base_url="", api_key="", dry_run=True),
                               "config.json", check_paths=False) == []


def test_paths_and_window_pair_are_checked_only_when_requested(tmp_path):
    values = valid_config(dataset="missing.jsonl", window_manifest="window.json", window=-1)
    assert codes(audit_config_values(values, "config.json", tmp_path)) == [
        "WINDOW_PAIR_INVALID", "CONFIG_PATH_MISSING", "CONFIG_PATH_MISSING",
    ]
    assert codes(audit_config_values(values, "config.json", tmp_path, check_paths=False)) == ["WINDOW_PAIR_INVALID"]
    (tmp_path / "missing.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "window.json").write_text("{}", encoding="utf-8")
    assert "CONFIG_PATH_MISSING" not in codes(audit_config_values(values, "config.json", tmp_path))


def test_disabled_controls_are_disclosed():
    findings = audit_config_values(valid_config(provenance_enabled=False, publish=False), "config.json")
    assert codes(findings) == ["PROVENANCE_DISABLED", "PUBLISH_DISABLED"]


def test_clean_matrix_has_no_findings():
    assert audit_matrix_payload(valid_matrix(), "models.json") == []


@pytest.mark.parametrize("payload", [None, "bad", {"defaults": [], "models": {}}, {"models": [1]}])
def test_matrix_shape_errors_are_structured(payload):
    findings = audit_matrix_payload(payload, "models.json")
    assert any(item["code"] in {"MATRIX_SHAPE_INVALID", "MATRIX_ENTRY_INVALID"} for item in findings)
    assert all(item["severity"] == "error" for item in findings)


def test_matrix_duplicate_active_names_and_disabled_entries():
    data = valid_matrix()
    data["models"].append({**data["models"][0], "name": "SUT"})
    assert codes(audit_matrix_payload(data)) == ["MATRIX_DUPLICATE_NAME"]
    data["models"][-1]["enabled"] = False
    assert audit_matrix_payload(data) == []


def test_matrix_merges_defaults_and_reports_inherited_kappa():
    data = valid_matrix()
    del data["models"][0]["judge_kappa"]
    data["defaults"]["judge_kappa"] = None
    findings = audit_matrix_payload(data)
    assert codes(findings) == ["KAPPA_UNVERIFIED"]
    assert findings[0]["sourceRefs"] == ["models.json#/models/0"]


def test_matrix_detects_dataset_conflict_and_missing_fields():
    data = {"models": [{"name": "a", "suite": "core", "dataset": "smoke"}]}
    findings = audit_matrix_payload(data, check_paths=False)
    assert set(codes(findings)) == {"MATRIX_DATASET_CONFLICT", "MATRIX_ENDPOINT_MISSING",
                                    "MATRIX_MODEL_MISSING", "MATRIX_KEY_SOURCE_UNKNOWN", "KAPPA_UNVERIFIED"}
    conflict = next(item for item in findings if item["code"] == "MATRIX_DATASET_CONFLICT")
    assert len(conflict["sourceRefs"]) == 2


def test_matrix_never_exposes_nested_inline_secrets():
    data = valid_matrix()
    data["models"][0]["api_key"] = "sk-do-not-leak"
    data["models"][0]["nested"] = {"access_token": "token-do-not-leak"}
    rendered = dumps_report(build_audit_report(audit_matrix_payload(data)))
    assert "sk-do-not-leak" not in rendered
    assert "token-do-not-leak" not in rendered
    assert rendered.count("MATRIX_INLINE_SECRET") == 2


@pytest.mark.parametrize("field,value", [("workers", 0), ("judge_samples", 0), ("repeat", 0),
                                         ("limit", -1), ("judge_kappa", 2)])
def test_matrix_invalid_values_are_errors(field, value):
    data = valid_matrix()
    data["models"][0][field] = value
    findings = audit_matrix_payload(data)
    assert any(item["severity"] == "error" and item["subject"] == "sut" for item in findings)


def test_missing_suite_file_is_evidence_backed(tmp_path):
    findings = audit_matrix_payload(valid_matrix(), "models.json", tmp_path)
    assert codes(findings) == ["MATRIX_DATASET_MISSING"]


def test_report_summary_and_strict_exit_code():
    findings = [
        {"severity": "error", "code": "E", "message": "", "subject": "", "sourceRefs": [], "confidence": "high"},
        {"severity": "warning", "code": "W", "message": "", "subject": "", "sourceRefs": [], "confidence": "unknown"},
    ]
    report = build_audit_report(findings, {"run_config": "audited"})
    assert report["schema_version"] == "1.0"
    assert report["status"] == "error"
    assert report["summary"] == {"total": 2, "error": 1, "warning": 1, "info": 0}
    assert report["state"]["coverage"] == {"run_config": "audited"}
    assert audit_exit_code(report) == 0
    assert audit_exit_code(report, strict=True) == 1
    assert audit_exit_code(build_audit_report([]), strict=True) == 0
    assert dumps_report(report) == dumps_report(report)


def test_verify_step_checks_positive_negative_and_redaction():
    from scripts.verify import step_config_audit

    step = step_config_audit()
    assert step.ok, step.detail
    assert "反例捕获" in step.detail


def test_cli_is_read_only_deterministic_and_strict_only_changes_exit_code(tmp_path):
    matrix = tmp_path / "models.json"
    matrix.write_text(json.dumps({"models": [{"name": "bad", "model": "bad", "api_key": "hidden-secret"}]}),
                      encoding="utf-8")
    before = matrix.read_bytes()
    command = [sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
               "--matrix", str(matrix), "--no-check-paths"]
    normal = subprocess.run(command, capture_output=True, text=True, check=False)
    strict = subprocess.run(command + ["--strict"], capture_output=True, text=True, check=False)
    assert normal.returncode == 0 and strict.returncode == 1
    assert normal.stdout == strict.stdout
    assert "hidden-secret" not in normal.stdout
    assert json.loads(normal.stdout)["state"]["coverage"]["environment_secrets"] == "unknown"
    assert matrix.read_bytes() == before
    assert list(tmp_path.iterdir()) == [matrix]


def test_cli_missing_matrix_still_emits_valid_report(tmp_path):
    result = subprocess.run([sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
                             "--matrix", "absent.json", "--strict"], capture_output=True, text=True, check=False)
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["findings"][0]["code"] == "MATRIX_READ_FAILED"
    assert report["state"]["coverage"]["model_matrix"] == "not_supplied"
