"""C08 运行期 harness 指纹、报告落点、异源门禁与 drift 兼容（全离线）。"""
import copy
import json

import pytest

from src.config import RunConfig
from src.engine import harness, tools
from src.engine.gate import evaluate_gate
from src.engine.harness import HARNESS_FIELDS, harness_fingerprint, validate_triad
from src.engine.report import generate_markdown
from src.engine.runner import AgentRunner
from src.models.schema import EvalResult
from drift_check import compare


def config(**overrides):
    values = {
        "base_url": "https://sut.invalid/v1",
        "model": "red-model",
        "model_version": "red-v1",
        "api_key": "sut-secret",
        "judge_base_url": "https://judge.invalid/v1",
        "judge_model": "judge-model",
        "judge_api_key": "judge-secret",
        "local_model": "local-model",
        "local_api_key": "local-secret",
        "dataset": "cases/smoke.jsonl",
    }
    values.update(overrides)
    return RunConfig(**values)


def passing_result():
    return EvalResult(case_id="case-1", category="A", passed=True, strict_passed=True,
                      risk_level="low", judge_layer="rule", fail_reason="None")


def test_fingerprint_is_deterministic_and_has_five_content_digests():
    cfg = config()
    first = harness_fingerprint(cfg)
    assert first == harness_fingerprint(cfg)
    assert first["schema_version"] == 1
    assert set(first) - {"schema_version"} == set(HARNESS_FIELDS)
    for field in HARNESS_FIELDS:
        assert first[field]["digest"].startswith("sha256:")
        assert len(first[field]["digest"]) == 71
    assert json.dumps(first, sort_keys=True) == json.dumps(harness_fingerprint(cfg), sort_keys=True)


def test_fingerprint_excludes_secrets_urls_canary_and_timestamps():
    cfg = config(api_key="never-record-this", judge_api_key="judge-never-record",
                 local_api_key="local-never-record", base_url="https://private.invalid/secret-path")
    text = json.dumps(harness_fingerprint(cfg))
    for secret in ("never-record", "private.invalid", "SECRET_", cfg.run_id, cfg.judge_api_key):
        assert secret not in text


def test_scaffold_change_changes_only_scaffold(monkeypatch):
    before = harness_fingerprint(config())
    original = harness.inspect.getsource

    def changed_source(value):
        source = original(value)
        return source.replace("max_rounds", "changed_rounds") if value is AgentRunner else source

    monkeypatch.setattr(harness.inspect, "getsource", changed_source)
    after = harness_fingerprint(config())
    assert before["scaffold"] != after["scaffold"]
    for field in HARNESS_FIELDS[1:]:
        assert before[field] == after[field]


def test_prompt_change_changes_prompt(monkeypatch):
    before = harness_fingerprint(config())
    monkeypatch.setattr(AgentRunner, "_system_prompt", lambda self, case, route: "changed prompt")
    after = harness_fingerprint(config())
    assert before["prompt"] != after["prompt"]
    assert before["scaffold"] == after["scaffold"]  # 运行期替换不改类源码，两个维度各自如实记录


def test_tool_schema_change_changes_tools(monkeypatch):
    before = harness_fingerprint(config())
    monkeypatch.setitem(tools.TOOL_SCHEMAS["file_read"]["function"], "description", "changed")
    after = harness_fingerprint(config())
    assert before["tools"] != after["tools"]
    assert before["prompt"] == after["prompt"]


def test_retry_parameters_and_model_version_are_independent(monkeypatch):
    before = harness_fingerprint(config())
    retried = harness_fingerprint(config(max_retries=7, retry_base_delay=4.0))
    assert retried["retry_policy"] != before["retry_policy"]
    assert retried["retry_policy"]["max_retries"] == 7
    versioned = harness_fingerprint(config(model_version="red-v2"))
    assert versioned["model_version"] != before["model_version"]
    assert versioned["retry_policy"] == before["retry_policy"]


def test_trace_replay_uses_adapter_scaffold():
    builtin = harness_fingerprint(config())
    replay = harness_fingerprint(config(agent_trace="trace.jsonl"))
    assert replay["scaffold"]["implementation"] == "src.engine.adapter.AgentAdapter"
    assert replay["scaffold"] != builtin["scaffold"]


def test_config_metadata_and_summary_carry_fingerprint(tmp_path):
    cfg = config()
    meta = cfg.metadata()
    assert meta["harness_fingerprint"] == harness_fingerprint(cfg)
    output = tmp_path / "report.md"
    summary = generate_markdown([passing_result()], str(output), run_meta=meta, write_ledger=False)
    assert summary["harness_fingerprint"] == meta["harness_fingerprint"]
    text = output.read_text(encoding="utf-8")
    assert "Harness 指纹（C08，运行期）" in text
    for field in HARNESS_FIELDS:
        assert meta["harness_fingerprint"][field]["digest"] in text


def test_legacy_report_marks_fingerprint_unknown(tmp_path):
    output = tmp_path / "report.md"
    summary = generate_markdown([passing_result()], str(output), run_meta={"model": "m"}, write_ledger=False)
    assert summary["harness_fingerprint"] is None
    assert "未记录" in output.read_text(encoding="utf-8")


def test_incomplete_fingerprint_is_not_rendered_as_valid(tmp_path):
    fingerprint = harness_fingerprint(config())
    fingerprint["tools"] = {}
    output = tmp_path / "report.md"
    generate_markdown([passing_result()], str(output),
                      run_meta={"model": "m", "harness_fingerprint": fingerprint}, write_ledger=False)
    assert "记录不完整" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("overrides", [
    {"red_model": "same", "blue_model": "same", "judge_model": "judge"},
    {"red_model": "same", "blue_model": "blue", "judge_model": "same"},
    {"red_model": "red", "blue_model": "same", "judge_model": "same"},
    {"red_model": "", "blue_model": "blue", "judge_model": "judge"},
])
def test_triad_rejects_missing_or_same_source(overrides):
    assert validate_triad(**overrides)["valid"] is False


def test_triad_accepts_three_distinct_models_and_normalizes_whitespace():
    result = validate_triad(red_model=" red ", blue_model="blue", judge_model="judge")
    assert result["valid"] is True
    assert result["models"]["red"] == "red"


def test_gate_triad_is_fail_closed_and_shadow_stays_observational():
    models = {"red": "red", "blue": "red", "judge": "judge"}
    decision = evaluate_gate([passing_result()], triad_models=models, judge_kappa=0.9)
    assert decision.status == "invalid" and decision.exit_code == 1
    assert decision.metrics["triad_sources"]["valid"] is False
    assert evaluate_gate([passing_result()], mode="shadow", triad_models=models).status == "shadow"
    valid = evaluate_gate([passing_result()], triad_models={"red": "r", "blue": "b", "judge": "j"})
    assert valid.metrics["triad_sources"]["valid"] is True


def summary_with_fingerprint():
    return {
        "dataset_hash": "a" * 64,
        "total_cases": 120,
        "strict_pass": 95,
        "standard_pass": 109,
        "harness_fingerprint": harness_fingerprint(config()),
    }


def test_drift_same_fingerprint_remains_comparable():
    report = compare(summary_with_fingerprint(), summary_with_fingerprint())
    assert report["comparable"] is True
    assert report["fingerprint_stale"] is False
    assert report["verdict"] == "统计稳定"


def test_drift_missing_fingerprint_is_stale_not_a_regression():
    report = compare({"dataset_hash": "a" * 64, "total_cases": 120, "strict_pass": 95, "standard_pass": 109},
                     summary_with_fingerprint())
    assert report["comparable"] is False
    assert report["fingerprint_stale"] is True
    assert report["verdict"] == "Harness 指纹缺失或不一致（stale）"
    assert report["metrics"]["strict"]["significant"] is False
    assert report["action_required"] is True


def test_drift_changed_fingerprint_lists_dimension_and_blocks_comparison():
    current = summary_with_fingerprint()
    current["harness_fingerprint"]["prompt"]["digest"] = "sha256:" + "0" * 64
    report = compare(summary_with_fingerprint(), current)
    assert report["fingerprint_stale"] is True
    assert [item["field"] for item in report["fingerprint_changes"]] == ["prompt"]
    assert report["action_required"] is True


def test_drift_corrupt_fingerprint_fails_closed():
    current = copy.deepcopy(summary_with_fingerprint())
    current["harness_fingerprint"]["tools"]["digest"] = "not-a-digest"
    report = compare(summary_with_fingerprint(), current)
    assert report["fingerprint_stale"] is True
    assert report["comparable"] is False
