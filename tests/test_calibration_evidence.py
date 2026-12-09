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
        "source_batch": "20261118-131428",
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


# ---------- 投影源可指向重判输出：κ 的出处必须与历史明细同源 ----------

_ALLOWED = ("reports/runs/", "docs/c02-judge-calibration/")


def _rejudge_fixture(tmp_path, monkeypatch):
    """造「重判改写了判定」的场景：历史明细基于重判输出，跑批 run 里是重判前的旧判定。"""
    spec = dict(_fixture(tmp_path, monkeypatch))
    rejudge_dir = "docs/c02-judge-calibration/test/recal-out-v2"
    batch = tmp_path / "reports" / "runs" / spec["run_id"] / "results.jsonl"
    flipped = []
    for row in (json.loads(line) for line in batch.read_text(encoding="utf-8").splitlines()):
        payload = dict(row["result"])
        if payload["case_id"] == "bad":
            payload.update({"strict_passed": True, "failure_stage": None})
        flipped.append({"result": payload})
    _write_jsonl(tmp_path / rejudge_dir / "results.jsonl", flipped)
    report = evidence.calibrate(
        evidence.load_labels(tmp_path / spec["labels_path"]),
        evidence.load_judgements(tmp_path / rejudge_dir / "results.jsonl"),
        exclude_invalid=True,
    )
    assert report["kappa"] != 1.0
    (tmp_path / spec["detail_file"]).write_text(
        json.dumps({**evidence._metrics(report), "unmatched_results": ["unmatched"]}), encoding="utf-8")
    spec["source_results_dir"] = rejudge_dir
    monkeypatch.setattr(evidence, "MODEL_SPECS", (spec,))
    return spec, rejudge_dir


def test_repo_path_accepts_any_allowed_prefix(tmp_path):
    for value in ("docs/c02-judge-calibration/x/results.jsonl", "reports/runs/y/results.jsonl"):
        assert evidence._repo_path(tmp_path, value, _ALLOWED) == tmp_path / value
    for bad in ("workspace/y/results.jsonl", "/etc/passwd", "docs/c02-judge-calibration/../../escape/x.json"):
        with pytest.raises(ValueError, match="证据路径必须位于"):
            evidence._repo_path(tmp_path, bad, _ALLOWED)


def test_projection_follows_source_results_dir(tmp_path, monkeypatch):
    spec, rejudge_dir = _rejudge_fixture(tmp_path, monkeypatch)
    manifest = evidence.write_evidence(tmp_path)

    assert manifest["models"][0]["source_results_path"] == f"{rejudge_dir}/results.jsonl"
    rows = [json.loads(line) for line in (tmp_path / spec["results_path"]).read_text(encoding="utf-8").splitlines()]
    assert next(row for row in rows if row["case_id"] == "bad")["strict_passed"] is True

    # 克隆场景：重判原始件与本机 run 都不在场，只靠入库投影仍能复算同一个 κ
    for source in (tmp_path / "reports" / "runs" / spec["run_id"]).iterdir():
        source.unlink()
    (tmp_path / rejudge_dir / "results.jsonl").unlink()
    expected = manifest["models"][0]["expected_calibration"]
    assert evidence.validate_evidence(tmp_path) == [f"test-model κ={expected['kappa']} n={expected['matched']}"]


def test_projection_from_stale_source_fails_closed(tmp_path, monkeypatch):
    spec, _ = _rejudge_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(evidence, "MODEL_SPECS", (
        {key: value for key, value in spec.items() if key != "source_results_dir"},))
    evidence.write_evidence(tmp_path)
    with pytest.raises(ValueError, match="与历史 kappa 明细不一致"):
        evidence.validate_evidence(tmp_path)


def _tamper_index(root, field, value):
    index_path = root / evidence.EVIDENCE_INDEX
    manifest = json.loads(index_path.read_text(encoding="utf-8"))
    manifest["models"][0][field] = value
    index_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


def test_source_results_path_still_rejects_outside_allowed_prefixes(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    evidence.write_evidence(tmp_path)
    _tamper_index(tmp_path, "source_results_path", "workspace/20261118-131428-test/results.jsonl")
    with pytest.raises(ValueError, match="证据路径必须位于"):
        evidence.validate_evidence(tmp_path)


def test_relaxing_results_prefix_does_not_relax_config_prefix(tmp_path, monkeypatch):
    """放宽只针对判定投影源；配置出处仍只认跑批 run，防止放宽顺手泄露到另一字段。"""
    _fixture(tmp_path, monkeypatch)
    evidence.write_evidence(tmp_path)
    _tamper_index(tmp_path, "source_config_path", "docs/c02-judge-calibration/test/config.json")
    with pytest.raises(ValueError, match="证据路径必须位于 reports/runs/"):
        evidence.validate_evidence(tmp_path)
