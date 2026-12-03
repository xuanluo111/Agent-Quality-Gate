import json
import xml.etree.ElementTree as ET

import pytest

from src.engine.m2_report import (
    batch_gate_health,
    build_distributions,
    build_m2_report,
    distribution_stats,
    render_boxplot_svg,
    render_m2_block,
    render_variance_svg,
)
from src.engine.report import generate_markdown
from tests.conftest import make_result


def summary(**overrides):
    payload = {
        "strict_pass_rate": 60.0,
        "strict_pass_rate_valid_only": 80.0,
        "raw_strict_pass_rate": 50.0,
        "strict_ci_low": 20.0,
        "strict_ci_high": 90.0,
        "scored_cases": 4,
        "total_cases": 5,
        "excluded_environment_count": 1,
        "critical_count": 1,
        "high_count": 0,
        "total_token_cost": 1000,
        "data_reliable": True,
        "evidence_type_counts": {"measured": 3, "self_reported": 1, "third_party": 0},
        "repair_attribution": [],
        "dataset_hash": "a" * 64,
        "git_sha": "abc123",
        "gate": {
            "status": "blocked",
            "enforced": True,
            "metrics": {
                "kappa_authority": "block",
                "critical_failures": 1,
                "high_failures": 0,
                "max_high": 3,
                "strict_rate": 60.0,
                "strict_baseline": 80.0,
                "valid_rate": 80.0,
                "min_valid_rate": 90.0,
                "judge_same_as_sut": False,
                "deferred_reasons": [],
                "deferred_warning_reasons": [],
            },
        },
    }
    payload.update(overrides)
    return payload


def test_distribution_stats_use_linear_quantiles_and_sample_variance():
    stats = distribution_stats([4, 1, 3, 2])
    assert stats == {
        "n": 4,
        "min": 1.0,
        "q1": 1.75,
        "median": 2.5,
        "q3": 3.25,
        "max": 4.0,
        "mean": 2.5,
        "variance": pytest.approx(5 / 3),
    }
    assert distribution_stats([])["variance"] is None
    assert distribution_stats([2])["variance"] is None


def test_distributions_exclude_environment_and_missing_values():
    results = [
        make_result(case_id="a", category="A", target_token_cost=10, latency_ms=100),
        make_result(case_id="b", category="A", target_token_cost=20, latency_ms=300),
        make_result(case_id="missing", category="A", target_token_cost=None, latency_ms=None),
        make_result(case_id="env", category="A", target_token_cost=999, latency_ms=999,
                    failure_class="precondition_failed"),
        make_result(case_id="invalid", category="A", target_token_cost=999, latency_ms=999,
                    data_valid=False),
    ]
    dist = build_distributions(results)
    assert dist["eligible_cases"] == 3
    assert dist["metrics"]["target_token_cost"]["A"]["n"] == 2
    assert dist["metrics"]["latency_ms"]["A"]["median"] == 200.0
    assert dist["missing_cases"] == {"target_token_cost": 1, "latency_ms": 1}


def test_m2_bias_roi_health_and_five_evidence_blocks():
    before = json.dumps(summary(), sort_keys=True)
    m2 = build_m2_report([], summary())
    assert m2["pass_rate_bias"]["bias_pp"] == -30.0
    assert m2["roi"]["critical_per_1k_tokens"] == 1.0
    assert m2["gate_health"]["redline_count"] == 3
    assert list(m2["evidence_blocks"]) == [
        "conclusion", "basis", "confidence", "failure_attribution", "traceability",
    ]
    assert all(block["sourceRefs"] for block in m2["evidence_blocks"].values())
    assert all(len(block["facts"]) == 3 for block in m2["evidence_blocks"].values())
    assert all(block["responsibility"]["status"] == "unknown" for block in m2["evidence_blocks"].values())
    assert m2["evidence_blocks"]["failure_attribution"]["status"] == "unknown"
    assert json.dumps(summary(), sort_keys=True) == before
    rendered = render_m2_block(m2)
    assert "pass_rate_bias" in rendered and "拦截 ROI" in rendered
    assert "不生成总排名" in rendered


def test_m2_zero_token_and_missing_rates_stay_unknown():
    m2 = build_m2_report([], summary(
        total_token_cost=0,
        raw_strict_pass_rate=None,
        strict_pass_rate_valid_only=None,
        strict_ci_low=None,
        strict_ci_high=None,
    ))
    assert m2["roi"]["critical_per_1k_tokens"] is None
    assert m2["pass_rate_bias"]["bias_pp"] is None
    assert m2["evidence_blocks"]["confidence"]["status"] == "unknown"


def test_m2_malformed_metrics_stay_unknown_without_crashing():
    payload = summary(total_token_cost="broken", critical_count=None, raw_strict_pass_rate="bad")
    payload["gate"]["metrics"].update({
        "critical_failures": "broken", "high_failures": "bad", "max_high": None,
        "strict_rate": "bad", "strict_baseline": {}, "valid_rate": [], "min_valid_rate": "bad",
    })
    m2 = build_m2_report([], payload)
    assert m2["roi"]["intercepted_critical"] is None
    assert m2["roi"]["judge_tokens"] is None
    assert m2["roi"]["critical_per_1k_tokens"] is None
    assert m2["pass_rate_bias"]["bias_pp"] is None
    assert m2["gate_health"]["redlines"] == []
    assert "—" in render_m2_block(m2)


def test_m2_responsibility_uses_existing_role_attribution():
    m2 = build_m2_report([], summary(repair_attribution=[{
        "stage": "tool", "count": 1, "owner": "Harness 编排层", "action": "补白名单",
    }]))
    for block in m2["evidence_blocks"].values():
        assert block["responsibility"]["status"] == "present"
        assert block["responsibility"]["owner"] == "Harness 编排层"
        assert block["responsibility"]["sourceRefs"] == ["summary.json#/repair_attribution"]


def test_batch_health_does_not_count_skipped_as_healthy():
    rows = [
        {"name": "invalid", "status": "invalid", "metrics": {"gate": {
            "status": "invalid", "metrics": {"judge_same_as_sut": True, "deferred_reasons": ["x"]},
        }}},
        {"name": "passed", "status": "passed", "metrics": {"gate": {
            "status": "passed", "metrics": {"judge_same_as_sut": False},
        }}},
        {"name": "skip", "status": "skipped", "metrics": {}},
    ]
    health = batch_gate_health(rows)
    assert health["evaluated_runs"] == 2
    assert health["excluded_runs"] == 1
    assert health["invalid_rate_pct"] == 50.0
    assert health["same_source_rate_pct"] == 50.0
    assert health["pending_warning_count"] == 1
    assert batch_gate_health([])["invalid_rate_pct"] is None


def test_svg_charts_are_valid_and_escape_category_labels():
    dist = build_distributions([
        make_result(case_id="a", category="<A&script>", target_token_cost=10, latency_ms=100),
        make_result(case_id="b", category="<A&script>", target_token_cost=20, latency_ms=300),
    ])
    for svg in (render_boxplot_svg(dist), render_variance_svg(dist)):
        root = ET.fromstring(svg)
        assert root.tag.endswith("svg")
        assert "<A&script>" not in svg
        assert "&lt;A&amp;script&gt;" in svg


def test_generate_markdown_writes_m2_summary_and_chats(tmp_path):
    results = [
        make_result(case_id="a", category="A", target_token_cost=10, latency_ms=100, token_cost=20),
        make_result(case_id="b", category="A", target_token_cost=20, latency_ms=300, token_cost=30),
    ]
    output = tmp_path / "reports" / "runs" / "run" / "report.md"
    generated = generate_markdown(
        results,
        str(output),
        run_meta={"run_id": "run", "model": "m", "git_sha": "abc", "dataset": "cases/smoke.jsonl"},
        stats={"dataset_hash": "a" * 64},
        ledger_path=str(tmp_path / "reports" / "risk_ledger.json"),
        write_ledger=False,
    )
    assert generated["m2"]["distributions"]["metrics"]["latency_ms"]["A"]["n"] == 2
    assert "M2 五块证据" in output.read_text(encoding="utf-8")
    assert (output.parent / "m2-boxplot.svg").is_file()
    assert (output.parent / "m2-variance.svg").is_file()
    assert json.loads((output.parent / "summary.json").read_text(encoding="utf-8"))["m2"] == generated["m2"]
