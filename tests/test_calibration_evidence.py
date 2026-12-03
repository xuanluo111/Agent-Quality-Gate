"""T02 最小脱敏校准证据：生成、复算与反例。"""

import json

import pytest

from scripts import calibration_evidence as evidence


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _fixture(root, monkeypatch, suffix=""):
    spec = {
        "sut_model": "test-model",
        "run_id": "20261118-131428-test",
        "labels_path": "docs/c02-judge-calibration/test/labels.batch1.jsonl",
        "detail_file": "docs/c02-judge-calibration/test/kappa.json",
        "results_path": "docs/c02-judge-calibration/test/results.calibration.jsonl",
    }
    monkeypatch.setattr(evidence, "MODEL_SPECS", (spec,))
    labels = [
        {"case_id": "ok", "human_passed": True, "human_stage": None},
        {"case_id": "bad", "human_passed": False, "human_stage": "generation"},
        {"case_id": "truncated", "human_passed": False, "human_stage": None},
    ]
    _write_jsonl(root / spec["labels_path"], labels)
    results = [
        {"result": {"case_id": "ok", "strict_passed": True, "failure_stage": None, "judge_layer": "llm", "data_valid": True,
                    "agent_response": f"secret{suffix}", "evidence": "raw evidence"}},
        {"result": {"case_id": "bad", "strict_passed": False, "failure_stage": "generation", "judge_layer": "llm", "data_valid": True,
                    "agent_response": f"secret{suffix}"}},
        {"result": {"case_id": "truncated", "strict_passed": False, "failure_stage": None, "judge_layer": "harness", "data_valid": False,
                    "agent_response": f"secret{suffix}"}},
        {"result": {"case_id": "unmatched", "strict_passed": True, "failure_stage": None, "judge_layer": "llm", "data_valid": True,
                    "agent_response": f"secret{suffix}"}},
    ]
    _write_jsonl(root / "reports/runs" / spec["run_id"] / "results.jsonl", results)
    config = {field: "" for field in evidence.SAFE_CONFIG_FIELDS}
    config.update({"model": "test-model", "api_key": "***", "output_root": "/Users/private/reports"})
    config_path = root / "reports/runs" / spec["run_id"] / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    report = evidence.calibrate(
        evidence.load_labels(root / spec["labels_path"]),
        evidence.load_judgements(root / "reports/runs" / spec["run_id"] / "results.jsonl"),
        exclude_invalid=True,
    )
    detail = {**evidence._metrics(report), "unmatched_results": ["unmatched"]}
    detail_path = root / spec["detail_file"]
    detail_path.write_text(json.dumps(detail), encoding="utf-8")
    return spec


def test_projection_keeps_only_calibration_fields():
    payload = {
        "case_id": "c1", "strict_passed": True, "failure_stage": None, "judge_layer": "llm", "data_valid": True,
        "agent_response": "secret", "evidence": "secret", "trace": {"tool_results": ["secret"]},
    }
    assert evidence.project_result(payload) == {key: payload[key] for key in evidence.RESULT_FIELDS}


@pytest.mark.parametrize("change", [
    {"strict_passed": "true"}, {"data_valid": 1}, {"failure_stage": 3}, {"judge_layer": None}, {"case_id": ""},
])
def test_projection_rejects_invalid_types(change):
    payload = {key: None for key in evidence.RESULT_FIELDS}
    payload.update({"case_id": "c1", "strict_passed": True, "failure_stage": None, "judge_layer": "llm", "data_valid": True})
    payload.update(change)
    with pytest.raises(ValueError):
        evidence.project_result(payload)


def test_generation_is_minimal_and_clone_validation_needs_no_source_runs(tmp_path, monkeypatch):
    spec = _fixture(tmp_path, monkeypatch)
    manifest = evidence.write_evidence(tmp_path)

    raw = (tmp_path / spec["results_path"]).read_text(encoding="utf-8")
    assert "secret" not in raw and "raw evidence" not in raw
    assert "api_key" not in json.dumps(manifest)
    assert "/Users/private" not in json.dumps(manifest)
    assert manifest["models"][0]["source_rows"] == 4
    assert manifest["models"][0]["result_rows"] == 3
    assert manifest["models"][0]["expected_calibration"]["kappa"] == 1.0

    # 模拟克隆：删掉本机源 run 后，校验仍只依赖仓库内证据。
    for source in (tmp_path / "reports/runs" / spec["run_id"]).iterdir():
        source.unlink()
    assert evidence.validate_evidence(tmp_path) == ["test-model κ=1.0 n=2"]


def test_generation_fails_closed_when_label_result_is_missing(tmp_path, monkeypatch):
    spec = _fixture(tmp_path, monkeypatch)
    path = tmp_path / "reports/runs" / spec["run_id"] / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    _write_jsonl(path, [row for row in rows if row["result"]["case_id"] != "bad"])
    with pytest.raises(ValueError, match="缺少标签对应结果"):
        evidence.write_evidence(tmp_path)


def test_generation_rejects_duplicate_result_ids(tmp_path, monkeypatch):
    spec = _fixture(tmp_path, monkeypatch)
    path = tmp_path / "reports/runs" / spec["run_id"] / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    _write_jsonl(path, rows + [rows[0]])
    with pytest.raises(ValueError, match="重复 case_id"):
        evidence.write_evidence(tmp_path)


def _refresh_results_hash(root, spec):
    index_path = root / evidence.EVIDENCE_INDEX
    manifest = json.loads(index_path.read_text(encoding="utf-8"))
    manifest["models"][0]["results_sha256"] = evidence._sha256((root / spec["results_path"]).read_bytes())
    index_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_validation_detects_payload_smuggled_into_evidence(tmp_path, monkeypatch):
    spec = _fixture(tmp_path, monkeypatch)
    evidence.write_evidence(tmp_path)
    path = tmp_path / spec["results_path"]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[0]["agent_response"] = "smuggled"
    _write_jsonl(path, rows)
    _refresh_results_hash(tmp_path, spec)
    with pytest.raises(ValueError, match="白名单外字段"):
        evidence.validate_evidence(tmp_path)


def test_validation_detects_modified_calibration_value(tmp_path, monkeypatch):
    spec = _fixture(tmp_path, monkeypatch)
    evidence.write_evidence(tmp_path)
    path = tmp_path / spec["results_path"]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[0]["strict_passed"] = False
    _write_jsonl(path, rows)
    _refresh_results_hash(tmp_path, spec)
    with pytest.raises(ValueError, match="复算指标与索引不一致"):
        evidence.validate_evidence(tmp_path)


def test_validation_detects_hash_drift(tmp_path, monkeypatch):
    spec = _fixture(tmp_path, monkeypatch)
    evidence.write_evidence(tmp_path)
    path = tmp_path / spec["labels_path"]
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="labels 与文件内容不一致"):
        evidence.validate_evidence(tmp_path)
