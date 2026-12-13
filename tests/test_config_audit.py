import json
import re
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
from src.engine.judge import judge_prompt_fingerprint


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


# ---------- κ 出处与代际绑定（防止把切代前的 κ 回填进 models.json 而无人告警） ----------

EPOCH_OLD = "a" * 16
EPOCH_NEW = "b" * 16
FP_CUR = "sha256:cc0e1e294de3"


def calib_payload(judge="judge", sut="sut", epoch=EPOCH_OLD, fingerprint=FP_CUR, kappa=0.85, record_judge=None):
    record = {"sut_model": sut, "kappa": kappa, "n_paired": 20, "authority": "block"}
    if epoch is not None:
        record["dataset_epoch"] = epoch
    if fingerprint is not None:
        record["criteria_fingerprint"] = fingerprint
    if record_judge is not None:
        record["judge_model"] = record_judge
    return {"schema": "1.0", "judge_model": judge, "models": [record]}


def provenance_codes(findings):
    return {f["code"] for f in findings if f["code"].startswith("KAPPA_") and f["code"] != "KAPPA_UNVERIFIED"}


def audit_with(calibration, **kwargs):
    return audit_matrix_payload(valid_matrix(), calibration=calibration, **kwargs)


def test_kappa_provenance_is_skipped_when_no_calibration_supplied():
    # 回归护栏：不传标定记录时，行为必须与接入本能力之前完全一致
    assert provenance_codes(audit_matrix_payload(valid_matrix())) == set()
    assert codes(audit_matrix_payload(valid_matrix())) == []


def test_kappa_provenance_clean_when_epoch_and_fingerprint_match():
    findings = audit_with(calib_payload(), current_epoch=EPOCH_OLD, current_fingerprint=FP_CUR)
    assert provenance_codes(findings) == set()


def test_kappa_provenance_flags_record_without_epoch_binding():
    # 仓库现存 calibration.json 十条正是这种形态：只有 kappa 与日期，没有代际归属
    findings = audit_with(calib_payload(epoch=None, fingerprint=None))
    assert provenance_codes(findings) == {"KAPPA_CALIBRATION_UNBOUND"}


def test_kappa_provenance_flags_stale_epoch_and_names_both_sides():
    findings = audit_with(calib_payload(), current_epoch=EPOCH_NEW)
    assert "KAPPA_STALE_EPOCH" in provenance_codes(findings)
    stale = [f for f in findings if f["code"] == "KAPPA_STALE_EPOCH"][0]
    assert stale["evidence"]["record_epoch"] == EPOCH_OLD
    assert stale["evidence"]["current_epoch"] == EPOCH_NEW


def test_kappa_provenance_flags_stale_criteria_fingerprint():
    findings = audit_with(calib_payload(), current_epoch=EPOCH_OLD, current_fingerprint="sha256:deadbeef0000")
    assert provenance_codes(findings) == {"KAPPA_STALE_FINGERPRINT"}


def test_kappa_provenance_flags_missing_record_for_this_sut():
    findings = audit_with(calib_payload(sut="someone-else"), current_epoch=EPOCH_OLD)
    assert provenance_codes(findings) == {"KAPPA_CALIBRATION_UNMATCHED"}


def test_kappa_provenance_flags_record_from_another_judge():
    # κ 是「裁判 × 被测模型」的组合值，跨裁判引用无意义
    findings = audit_with(calib_payload(judge="other-judge"), current_epoch=EPOCH_OLD)
    assert provenance_codes(findings) == {"KAPPA_JUDGE_MISMATCH"}


def test_kappa_provenance_record_level_judge_overrides_file_level():
    """记录自带裁判时以记录为准：文件顶层对得上不代表这条 κ 是你的裁判测的。

    聚合件一旦合入第二个裁判的产物，顶层那句只能替它自己那一代背书。这一例钉的是
    「新裁判的记录混进旧裁判文件」——旧实现只看顶层，此处会静默放行。
    """
    findings = audit_with(calib_payload(judge="judge", record_judge="other-judge"), current_epoch=EPOCH_OLD)
    assert provenance_codes(findings) == {"KAPPA_JUDGE_MISMATCH"}
    mismatch = [f for f in findings if f["code"] == "KAPPA_JUDGE_MISMATCH"][0]
    assert mismatch["evidence"] == {"record_judge": "other-judge",
                                    "declared_judge": "judge", "judge_scope": "record"}


def test_kappa_provenance_stale_file_level_judge_does_not_false_alarm():
    """记录已自陈裁判时，滞后的顶层声明不该把它误报成跨裁判引用。

    反方向的护栏：改判的依据是记录级字段本身，不是「谁把顶层改了」。缺这一例，
    实现会被写成「记录级优先否则一律报警」，换裁判后每台都得红，等于逼人事前抹字段。
    """
    findings = audit_with(calib_payload(judge="legacy-judge", record_judge="judge"), current_epoch=EPOCH_OLD)
    assert "KAPPA_JUDGE_MISMATCH" not in provenance_codes(findings)


def test_kappa_provenance_judge_name_comparison_is_case_insensitive():
    """裁判名归一只到大小写：`Judge` 与 `judge` 是同一个裁判，不该报跨裁判。

    真仓的裁判名散落在 run config、models.json、标定产物三处，靠手抄难免漂大小写；
    这里区分了就会报出一条「跨裁判引用」的假警——假警多了，真跨裁判引用反而没人看。
    """
    findings = audit_with(calib_payload(judge="JUDGE-Other"), current_epoch=EPOCH_OLD)
    mismatch = [f for f in findings if f["code"] == "KAPPA_JUDGE_MISMATCH"]
    assert mismatch and mismatch[0]["evidence"]["record_judge"] == "JUDGE-Other"
    assert "KAPPA_JUDGE_MISMATCH" not in provenance_codes(
        audit_with(calib_payload(judge="Judge"), current_epoch=EPOCH_OLD))


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_kappa_provenance_blank_record_level_judge_cannot_opt_out(blank):
    """空串／纯空白／null 都不算「记录自陈裁判」，不许用它把跨裁判检测关掉。"""
    payload = calib_payload(judge="other-judge")
    payload["models"][0]["judge_model"] = blank
    findings = audit_with(payload, current_epoch=EPOCH_OLD)
    assert "KAPPA_JUDGE_MISMATCH" in provenance_codes(findings)
    mismatch = [f for f in findings if f["code"] == "KAPPA_JUDGE_MISMATCH"][0]
    assert mismatch["evidence"]["judge_scope"] == "file"


def test_repo_calibration_judge_attribution_is_backed_by_tracked_evidence():
    """真仓聚合件声明的裁判必须与入库证据一致——换裁判后不许改顶层去迁就新记录。

    证据有两个独立来源，都不手填：`evidence-index.json` 的 `config_safe.judge_model`
    （回到 run 的 config.json 拷贝）与该条记录自己的重标产物顶层 `judge_model`。用证据里的
    裁判名去查该条记录，只要聚合件里任一记录的归属与证据不符，`KAPPA_JUDGE_MISMATCH` 就响。
    于是「把 sensenova 的新 κ 合进 glm 的文件」这件事只有记录级标注一条路可走——这正是
    现役 `models.json` 裁判与历史标定不同源时必须先补的口径。
    """
    calibration = repo_calibration()
    index = json.loads((REPO / "docs" / "c02-judge-calibration" / "evidence-index.json")
                       .read_text(encoding="utf-8"))
    checked = 0
    for entry in index["models"]:
        evidence_judge = str((entry.get("config_safe") or {}).get("judge_model") or "").strip()
        sut = str(entry.get("sut_model") or "")
        if not evidence_judge or not sut:
            continue
        record = next((m for m in calibration["models"] if m.get("sut_model") == sut), None)
        assert record is not None, f"{sut} 在证据索引里有出处，标定产物里却没有该记录"
        matrix = {
            "defaults": {"base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY"},
            "models": [{"name": sut, "model": sut, "judge_model": evidence_judge,
                        "judge_base_url": "https://judge.example/v1", "judge_kappa": record["kappa"]}],
        }
        mismatch = [f for f in audit_matrix_payload(matrix, calibration=calibration)
                    if f["code"] == "KAPPA_JUDGE_MISMATCH"]
        assert not mismatch, (
            f"{sut} 的 κ 裁判归属与入库证据不符（证据 {evidence_judge!r}）："
            f"{mismatch[0]['evidence']}"
        )
        # 第二个独立来源：该条记录自己的重标产物（recalibrate_judge.py 逐批写死顶层
        # judge_model）。两处一旦分叉，说明有一处是手改的——聚合件换裁判最常见的走嘴。
        detail = str(entry.get("detail_file") or "")
        detail_path = REPO / detail if detail else None
        if detail_path is not None and detail_path.is_file():
            own = str(json.loads(detail_path.read_text(encoding="utf-8")).get("judge_model") or "").strip()
            assert not own or own.casefold() == evidence_judge.casefold(), (
                f"{sut} 的重标产物 {detail} 自陈裁判 {own!r}，与证据索引 {evidence_judge!r} 分叉")
        checked += 1
    # 检面空转保护：索引若被清空或字段改名，本例会静默通过，那比没有更坏。
    assert checked >= 3, f"证据索引里可核裁判的条目不足（{checked}），本检面已空转"



def test_kappa_provenance_ignored_for_models_without_declared_kappa():
    data = valid_matrix()
    del data["models"][0]["judge_kappa"]
    findings = audit_matrix_payload(data, calibration=calib_payload(), current_epoch=EPOCH_OLD)
    assert codes(findings) == ["KAPPA_UNVERIFIED"]   # 不与出处告警叠加


def test_kappa_provenance_findings_are_warnings_with_common_shape():
    findings = audit_with(calib_payload(epoch=None, fingerprint=None), current_epoch=EPOCH_NEW)
    assert findings
    for item in provenance_codes(findings):
        f = [x for x in findings if x["code"] == item][0]
        assert f["severity"] == "warning"
        assert f["subject"] == "sut"
        assert f["sourceRefs"] == ["models.json#/models/0"]
        assert set(f) == {"severity", "code", "message", "subject", "sourceRefs", "confidence", "evidence"}


def test_kappa_provenance_normalizes_epoch_case_and_space():
    findings = audit_with(calib_payload(epoch="  " + EPOCH_OLD.upper() + " "), current_epoch=EPOCH_OLD)
    assert "KAPPA_STALE_EPOCH" not in provenance_codes(findings)


def test_kappa_provenance_matches_sut_name_case_insensitively():
    findings = audit_with(calib_payload(sut="  SUT "), current_epoch=EPOCH_OLD)
    assert "KAPPA_CALIBRATION_UNMATCHED" not in provenance_codes(findings)


def test_kappa_provenance_compares_nothing_when_current_epoch_unknown():
    findings = audit_with(calib_payload(), current_epoch=None, current_fingerprint=None)
    assert provenance_codes(findings) == set()


def test_cli_reports_unbound_kappa_when_calibration_supplied(tmp_path):
    matrix = tmp_path / "models.json"
    matrix.write_text(json.dumps({"models": [{"name": "sut", "model": "sut", "judge_model": "judge",
                                             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 0.9}]}),
                      encoding="utf-8")
    calibration = tmp_path / "calibration.json"
    calibration.write_text(json.dumps({"judge_model": "judge",
                                       "models": [{"sut_model": "sut", "kappa": 0.9, "authority": "block"}]}),
                           encoding="utf-8")
    result = subprocess.run([sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
                             "--matrix", str(matrix), "--calibration", str(calibration), "--no-check-paths"],
                            capture_output=True, text=True, check=False)
    report = json.loads(result.stdout)
    codes = {f["code"] for f in report["findings"]}
    assert "KAPPA_CALIBRATION_UNBOUND" in codes
    assert report["state"]["coverage"]["kappa_calibration"] == "audited"
    assert result.returncode == 0          # 只报不判：warning 不改退出码
    assert set(tmp_path.iterdir()) == {matrix, calibration}   # 零写入


def test_cli_checks_current_criteria_fingerprint(tmp_path):
    """CLI 必须把运行时判据指纹传进 C06，否则 KAPPA_STALE_FINGERPRINT 永远不可达。"""
    matrix = tmp_path / "models.json"
    matrix.write_text(json.dumps({"models": [{"name": "sut", "model": "sut", "judge_model": "judge",
                                             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 0.9}]}),
                      encoding="utf-8")
    calibration = tmp_path / "calibration.json"
    command = [sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
               "--matrix", str(matrix), "--calibration", str(calibration), "--no-check-paths"]

    def run_with(fingerprint):
        calibration.write_text(json.dumps({"judge_model": "judge", "models": [
            {"sut_model": "sut", "kappa": 0.9, "authority": "block", "criteria_fingerprint": fingerprint},
        ]}), encoding="utf-8")
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        assert result.returncode == 0          # warning 不改退出码
        return json.loads(result.stdout)

    current = judge_prompt_fingerprint()
    matching = run_with(current)
    assert "KAPPA_STALE_FINGERPRINT" not in {f["code"] for f in matching["findings"]}

    stale = run_with("sha256:deadbeef0000")
    finding = [f for f in stale["findings"] if f["code"] == "KAPPA_STALE_FINGERPRINT"]
    assert len(finding) == 1
    assert finding[0]["evidence"]["current_fingerprint"] == current
    assert finding[0]["evidence"]["record_fingerprint"] == "sha256:deadbeef0000"
    assert stale["state"]["coverage"]["kappa_calibration"] == "audited"
    assert set(tmp_path.iterdir()) == {matrix, calibration}   # 零写入


def test_cli_can_skip_calibration_cross_check(tmp_path):
    matrix = tmp_path / "models.json"
    matrix.write_text(json.dumps({"models": [{"name": "sut", "model": "sut", "judge_model": "judge",
                                             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 0.9}]}),
                      encoding="utf-8")
    command = [sys.executable, "scripts/audit_config.py", "--root", str(tmp_path), "--matrix", str(matrix),
               "--no-check-paths"]
    skipped = subprocess.run(command + ["--no-calibration"], capture_output=True, text=True, check=False)
    assert {f["code"] for f in json.loads(skipped.stdout)["findings"]} == set()
    assert json.loads(skipped.stdout)["state"]["coverage"]["kappa_calibration"] == "not_supplied"


def test_cli_missing_calibration_degrades_to_read_failed(tmp_path):
    matrix = tmp_path / "models.json"
    matrix.write_text(json.dumps({"models": [{"name": "sut", "model": "sut", "judge_model": "judge",
                                             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 0.9}]}),
                      encoding="utf-8")
    result = subprocess.run([sys.executable, "scripts/audit_config.py", "--root", str(tmp_path),
                             "--matrix", str(matrix), "--calibration", "absent.json", "--no-check-paths", "--strict"],
                            capture_output=True, text=True, check=False)
    report = json.loads(result.stdout)
    assert report["state"]["coverage"]["kappa_calibration"] == "read_failed"
    assert not {f["code"] for f in report["findings"] if f["code"].startswith("KAPPA_CALIBRATION")}
    assert result.returncode == 0          # 无对照不等于有问题：退化为不核对，不判红


# ---------- 仓库标定产物的代际绑定（把"旧 κ 能否复用"从口头纪律变成机器可查） ----------

REPO = Path(__file__).resolve().parents[1]
CALIB_PATH = REPO / "docs" / "c02-judge-calibration" / "calibration.json"
EPOCH_RE = re.compile(r"^[0-9a-f]{16}$")


def repo_calibration():
    return json.loads(CALIB_PATH.read_text(encoding="utf-8"))


def test_repo_calibration_records_are_epoch_bound():
    data = repo_calibration()
    assert data["models"], "标定产物不应为空"
    for record in data["models"]:
        epoch = str(record.get("dataset_epoch") or "")
        assert EPOCH_RE.match(epoch), f"{record.get('sut_model')} 的记录未绑定 16 位代际：{epoch!r}"
        assert record.get("epoch_evidence"), f"{record.get('sut_model')} 的代际缺出处指针"


def test_repo_calibration_binding_does_not_fabricate_criteria_fingerprint():
    """判据指纹是 T51 才引入的，11 月的 run 里没有留痕——没留痕就不许回填。"""
    for record in repo_calibration()["models"]:
        if record.get("criteria_fingerprint"):
            assert record.get("fingerprint_evidence"), \
                f"{record.get('sut_model')} 声明了判据指纹却没给出处"


def test_real_calibration_reports_stale_epoch_rather_than_unbound():
    from src.engine.dataset import CORPUS_PATH, dataset_sha256
    from src.engine.lineage import dataset_epoch

    current = dataset_epoch(dataset_sha256(REPO / CORPUS_PATH))
    data = repo_calibration()
    bound = data["models"][0]["sut_model"]
    entry = {"name": bound, "model": bound, "judge_model": data["judge_model"],
             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 1.0}
    findings = audit_matrix_payload({"models": [entry]}, "fixture.json", check_paths=False,
                                    calibration=data, current_epoch=current)
    codes = {f["code"] for f in findings if f["code"].startswith("KAPPA_")}
    assert "KAPPA_CALIBRATION_UNBOUND" not in codes
    if current != data["models"][0]["dataset_epoch"]:
        assert "KAPPA_STALE_EPOCH" in codes


def test_kappa_provenance_accepts_recalibrate_artifact_field_names():
    """recalibrate_judge.py 写的是 source_dataset_sha256／judge_prompt_version，
    审计若只认自造字段名，就会把将来真正跑出来的 κ 误判成"未绑定"。"""
    entry = {"name": "sut", "model": "sut", "judge_model": "judge",
             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 0.9}
    artifact = {"judge_model": "judge", "models": [{
        "sut_model": "sut", "kappa": 0.9,
        "source_dataset_sha256": EPOCH_OLD + "0" * 48,
        "judge_prompt_version": FP_CUR}]}
    findings = audit_matrix_payload({"models": [entry]}, "fixture.json", check_paths=False,
                                    calibration=artifact, current_epoch=EPOCH_OLD,
                                    current_fingerprint=FP_CUR)
    assert provenance_codes(findings) == set()


def test_kappa_provenance_flags_stale_via_recalibrate_artifact_epoch():
    entry = {"name": "sut", "model": "sut", "judge_model": "judge",
             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 0.9}
    artifact = {"judge_model": "judge", "models": [{
        "sut_model": "sut", "kappa": 0.9, "source_dataset_sha256": EPOCH_OLD + "0" * 48}]}
    findings = audit_matrix_payload({"models": [entry]}, "fixture.json", check_paths=False,
                                    calibration=artifact, current_epoch=EPOCH_NEW)
    assert "KAPPA_STALE_EPOCH" in provenance_codes(findings)
    assert "KAPPA_CALIBRATION_UNBOUND" not in provenance_codes(findings)


def test_kappa_provenance_accepts_full_hash_current_epoch_input():
    """调用方可能直接传完整 dataset_hash，代际比较必须同样按前 16 位收敛。"""
    entry = {"name": "sut", "model": "sut", "judge_model": "judge",
             "base_url": "https://sut.example/v1", "api_key_env": "SUT_KEY", "judge_kappa": 0.9}
    artifact = {"judge_model": "judge", "models": [{"sut_model": "sut", "kappa": 0.9,
                                                    "dataset_epoch": EPOCH_OLD}]}
    findings = audit_matrix_payload({"models": [entry]}, "fixture.json", check_paths=False,
                                    calibration=artifact, current_epoch=EPOCH_OLD + "0" * 48)
    assert "KAPPA_STALE_EPOCH" not in provenance_codes(findings)


# ---------- 标定出处的跨机可复核性（把「本机绿、克隆红」钉成机器可查） ----------

_TRACKED_CACHE: dict[str, bool] = {}


def _tracked_in_repo(rel_path: str) -> bool:
    """路径是否为 git 跟踪件（含被 .gitignore 默认排除但 `add -f` 强入库的件）。"""
    if rel_path not in _TRACKED_CACHE:
        _TRACKED_CACHE[rel_path] = bool(subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-files", "--", rel_path], cwd=REPO,
            capture_output=True, text=True, check=False).stdout.strip())
    return _TRACKED_CACHE[rel_path]


def _resolve_evidence_field(record: dict) -> str | None:
    """按 `epoch_evidence.field` 的定位式取代际值；支持 `dataset_epoch` 与 `rows[name=X].field`。"""
    ev = record.get("epoch_evidence") or {}
    rel = str(ev.get("summary_json") or "")
    target = REPO / rel if rel else None
    if target is None or not target.is_file():
        return None
    payload = json.loads(target.read_text(encoding="utf-8"))
    field = str(ev.get("field") or "")
    match = re.fullmatch(r"rows\[name=(.+)\]\.([A-Za-z_][A-Za-z0-9_]*)", field)
    if match:
        name, key = match.group(1), match.group(2)
        for row in payload.get("rows") or []:
            if row.get("name") == name:
                return str(row.get(key) or "") or None
        return None
    return str(payload.get(field) or "") or None


def test_repo_calibration_tracked_claim_matches_reality():
    """`tracked_in_git` 是自陈字段，谎报会让克隆者按不存在的证据去复核 κ 出处。

    动机：本轮实测 12/12 记录声称 false、指针却写向本机专属路径；而把它改抬成 true 时
    若不同步把路径换到真入库件，就会出现「声称入库但 ls-files 查不到」的自相矛盾——正是这条拦住它。
    """
    for record in repo_calibration()["models"]:
        ev = record.get("epoch_evidence") or {}
        path = str(ev.get("summary_json") or "")
        if ev.get("tracked_in_git") is True:
            assert _tracked_in_repo(path), \
                f"{record.get('sut_model')} 声称出处已入库，但 git ls-files 查不到 {path!r}"
        else:
            assert str(ev.get("note") or "").strip(), \
                f"{record.get('sut_model')} 的出处未入库却没写 note 说明跨机怎么复核"


def test_repo_calibration_current_epoch_provenance_resolves_from_repo():
    """绑当前判据代际的 κ 记录，出处必须在仓库内可解析且值对得上。

    只更严不放宽：旧代记录（仅供历史审计）允许出处留在本机，但**现役代**的阻断权依据
    必须能被克隆者独立复核——否则 `authority=block` 的 κ 就是本机专属声明。
    """
    from src.engine.dataset import CORPUS_PATH, dataset_sha256
    from src.engine.lineage import dataset_epoch

    current = dataset_epoch(dataset_sha256(REPO / CORPUS_PATH))
    declared = {m.get("dataset_epoch") for m in repo_calibration()["models"] if m.get("dataset_epoch")}
    records = [m for m in repo_calibration()["models"] if m.get("dataset_epoch") == current]
    # 仍然失败关闭，但要说清真因：现场代解不到任何标定记录，最常见不是「记录没写」，
    # 而是语料被**非权威口径**重建过——漏 `--enrich-t43` 会把 difficulty／env_type 洗成
    # unclassified（这两个字段不在任何输入源里），core 指纹当场换一代。让人去查标定文件
    # 而不是查构建口径，比红的本身更误事。
    assert records, (
        f"现役代 {current} 在 calibration.json 里找不到任何标定记录（已声明的代："
        f"{'、'.join(sorted(d for d in declared if d)) or '无'}）。若此处代际与 CHANGELOG"
        " 登记的现役代不符，先查重建口径：cases/core_suite.jsonl 是否被不带 --enrich-t43 的"
        " build_suite 调用洗过（见 verify 的「构建口径一致」项）"
    )
    for record in records:
        ev = record.get("epoch_evidence") or {}
        assert ev.get("tracked_in_git") is True, \
            f"现役代记录 {record.get('sut_model')} 的出处未入库：κ 的阻断权不可跨机复核"
        resolved = _resolve_evidence_field(record)
        assert resolved == record["dataset_epoch"], (
            f"{record.get('sut_model')} 的出处解析值 {resolved!r} 与声明 "
            f"{record['dataset_epoch']!r} 不一致（field={ev.get('field')!r}）")
