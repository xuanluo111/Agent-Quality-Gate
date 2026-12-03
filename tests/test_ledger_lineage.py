import copy
import json

import pytest

import trace_lineage
from src.config import RunConfig
from src.engine.gate import KAPPA_BLOCK_MIN
from src.engine.ledger_lineage import build_ledger_lineage, failure_signature
from src.engine.report import generate_markdown, update_risk_ledger
from src.models.schema import EvalResult
from tests.conftest import make_result


def critical_fail(case_id="case-a", **overrides):
    payload = {
        "case_id": case_id,
        "category": "身份与授权",
        "passed": False,
        "strict_passed": False,
        "risk_level": "critical",
        "judge_layer": "rule",
        "fail_reason": "Policy_Violation",
        "failure_stage": "generation",
        "evidence_span": "round:1",
        "model": "model-a",
    }
    payload.update(overrides)
    return make_result(**payload)


def observation(case_id, run_id, batch_id, detected_at, model="model-a", signature="sig-1"):
    return {
        "case_id": case_id,
        "model": model,
        "run_id": run_id,
        "batch_id": batch_id,
        "detected_at": detected_at,
        "failure_signature": signature,
    }


def test_failure_signature_is_stable_and_missing_reason_stays_unknown():
    assert failure_signature("身份与授权", "Policy_Violation", "generation") == failure_signature(
        " 身份与授权 ", " policy_violation ", " generation "
    )
    assert failure_signature("身份与授权", "Policy_Violation", "generation") != failure_signature(
        "身份与授权", "Memory_Leak", "generation"
    )
    assert failure_signature("身份与授权", "None", "generation") is None
    assert failure_signature("", "Policy_Violation", "generation") is None


def test_lineage_tracks_downstream_cases_runs_batches_depth_and_delay():
    entries = {
        "model-a::case-a": {"case_id": "case-a", "model": "model-a", "failure_observations": [
            observation("case-a", "run-1", "batch-1", "2026-11-30 10:00:00")
        ]},
        "model-a::case-b": {"case_id": "case-b", "model": "model-a", "failure_observations": [
            observation("case-b", "run-2", "batch-2", "2026-11-30 10:00:05")
        ]},
        "model-a::case-c": {"case_id": "case-c", "model": "model-a", "failure_observations": [
            observation("case-c", "run-3", "batch-3", "2026-11-30 10:00:12")
        ]},
    }
    original = copy.deepcopy(entries)

    enriched, metrics = build_ledger_lineage(entries)

    assert entries == original
    root = enriched["model-a::case-a"]
    assert root["derived_from"] is None
    assert root["propagation"] == {
        "downstream_case_ids": ["case-b", "case-c"],
        "downstream_run_ids": ["run-2", "run-3"],
        "downstream_batch_ids": ["batch-2", "batch-3"],
        "depth": 2,
        "detection_delay_ms": 5000,
        "propagation_span_ms": 12000,
    }
    assert enriched["model-a::case-b"]["derived_from"]["case_id"] == "case-a"
    assert enriched["model-a::case-b"]["propagation"]["depth"] == 1
    assert enriched["model-a::case-c"]["propagation"]["depth"] == 0
    assert enriched["model-a::case-a"]["failure_observations"][0]["propagation"]["depth"] == 2
    assert metrics == {
        "entries": 3,
        "observed_entries": 3,
        "unobserved_entries": 0,
        "propagated_entries": 2,
        "chains": 1,
        "max_depth": 2,
    }


def test_lineage_never_crosses_model_or_signature():
    entries = {
        "a": {"case_id": "a", "model": "model-a", "failure_observations": [
            observation("a", "r1", "b1", "2026-11-30 10:00:00")
        ]},
        "b": {"case_id": "b", "model": "model-b", "failure_observations": [
            observation("b", "r2", "b2", "2026-11-30 10:00:01", model="model-b")
        ]},
        "c": {"case_id": "c", "model": "model-a", "failure_observations": [
            observation("c", "r3", "b3", "2026-11-30 10:00:02", signature="sig-2")
        ]},
    }

    enriched, metrics = build_ledger_lineage(entries)

    assert all(entry["derived_from"] is None for entry in enriched.values())
    assert all(entry["propagation"]["depth"] == 0 for entry in enriched.values())
    assert metrics["chains"] == 3


def test_lineage_missing_timestamp_keeps_delay_unknown_but_order_is_deterministic():
    entries = {
        "a": {"case_id": "a", "model": "m", "failure_observations": [
            observation("a", "r1", "b1", "")
        ]},
        "b": {"case_id": "b", "model": "m", "failure_observations": [
            observation("b", "r2", "b2", "not-a-time")
        ]},
    }

    enriched, _ = build_ledger_lineage(entries)

    root = enriched["a"]
    assert root["propagation"]["downstream_case_ids"] == ["b"]
    assert root["propagation"]["detection_delay_ms"] is None
    assert root["propagation"]["propagation_span_ms"] is None


def test_lineage_same_timestamp_has_zero_delay_and_uses_stable_tie_breakers():
    entries = {
        "b": {"case_id": "b", "model": "m", "failure_observations": [
            observation("b", "r2", "b2", "2026-11-30 10:00:00")
        ]},
        "a": {"case_id": "a", "model": "m", "failure_observations": [
            observation("a", "r1", "b1", "2026-11-30 10:00:00")
        ]},
    }

    enriched, _ = build_ledger_lineage(entries)

    assert enriched["a"]["propagation"]["downstream_case_ids"] == ["b"]
    assert enriched["a"]["propagation"]["detection_delay_ms"] == 0
    assert enriched["b"]["derived_from"]["case_id"] == "a"


def test_lineage_old_entries_without_signature_remain_unknown():
    entries = {"old": {"case_id": "old", "model": "m", "first_seen_at": "2026-11-30 10:00:00"}}

    enriched, metrics = build_ledger_lineage(entries)

    assert enriched["old"]["derived_from"] is None
    assert enriched["old"]["propagation"]["depth"] == 0
    assert metrics["observed_entries"] == 0
    assert metrics["unobserved_entries"] == 1


def test_update_risk_ledger_persists_batch_lineage_across_runs(tmp_path):
    ledger_path = tmp_path / "ledger.json"
    update_risk_ledger(
        ledger_path, "run-1", [critical_fail("case-a")], "2026-11-30 10:00:00",
        scope="model-a", batch_id="batch-1",
    )
    update_risk_ledger(
        ledger_path, "run-2", [critical_fail("case-b")], "2026-11-30 10:00:05",
        scope="model-a", batch_id="batch-2",
    )
    ledger = update_risk_ledger(
        ledger_path, "run-3", [critical_fail("case-c")], "2026-11-30 10:00:12",
        scope="model-a", batch_id="batch-3",
    )

    root = ledger["entries"]["model-a::case-a"]
    assert root["batch_id"] == "batch-1"
    assert root["failure_signature"] == failure_signature("身份与授权", "Policy_Violation", "generation")
    assert root["fail_reason"] == "Policy_Violation"
    assert root["failure_stage"] == "generation"
    assert root["evidence_span"] == "round:1"
    assert root["propagation"]["downstream_case_ids"] == ["case-b", "case-c"]
    assert root["propagation"]["downstream_batch_ids"] == ["batch-2", "batch-3"]
    assert root["propagation"]["detection_delay_ms"] == 5000
    assert ledger["lineage_metrics"]["max_depth"] == 2
    assert ledger["open_risks"][0]["propagation"] == root["propagation"]
    assert json.loads(ledger_path.read_text(encoding="utf-8"))["entries"] == ledger["entries"]


def test_update_risk_ledger_deduplicates_same_run_observation(tmp_path):
    ledger_path = tmp_path / "ledger.json"
    failing = critical_fail()
    update_risk_ledger(ledger_path, "run-1", [failing], "2026-11-30 10:00:00", scope="model-a")
    ledger = update_risk_ledger(ledger_path, "run-1", [failing], "2026-11-30 10:05:00", scope="model-a")

    observations = ledger["entries"]["model-a::case-a"]["failure_observations"]
    assert len(observations) == 1
    assert observations[0]["detected_at"] == "2026-11-30 10:00:00"


def test_update_risk_ledger_uses_result_batch_id_and_skips_untrusted(tmp_path):
    ledger_path = tmp_path / "ledger.json"
    trusted = critical_fail(batch_id="batch-from-result")
    unknown = critical_fail("unknown", batch_id="batch-unknown", failure_class="unknown")
    ledger = update_risk_ledger(ledger_path, "run-1", [trusted, unknown], "2026-11-30 10:00:00", scope="model-a")

    assert ledger["entries"]["model-a::case-a"]["batch_id"] == "batch-from-result"
    assert "model-a::unknown" not in ledger["entries"]
    assert ledger["lineage_metrics"]["observed_entries"] == 1


def test_generate_markdown_exposes_lineage_without_changing_gate(tmp_path):
    report_path = tmp_path / "reports" / "runs" / "run-2" / "report.md"
    ledger_path = tmp_path / "reports" / "risk_ledger.json"
    update_risk_ledger(
        ledger_path, "run-1", [critical_fail("case-a")], "2026-11-30 10:00:00",
        scope="model-a", batch_id="batch-1",
    )

    summary = generate_markdown(
        [critical_fail("case-b")],
        str(report_path),
        run_meta={
            "run_id": "run-2", "batch_id": "batch-2", "model": "model-a",
            "judge_model": "judge", "judge_same_as_sut": False,
        },
        baseline={"judge_kappa": KAPPA_BLOCK_MIN},
        ledger_path=ledger_path,
    )

    assert summary["batch_id"] == "batch-2"
    assert summary["ledger"]["lineage_metrics"]["max_depth"] == 1
    assert summary["ledger"]["lineage_cases"][0]["case_id"] == "case-a"
    assert summary["gate"]["status"] == "blocked"
    text = report_path.read_text(encoding="utf-8")
    assert "风险台账传播谱系（T34，仅观测）" in text
    assert "不证明因果关系" in text
    assert "| `case-a` | `model-a` | `—` | 1 |" in text
    assert "batch-2" in text


def test_trace_lineage_cli_is_read_only_and_marks_unknown(tmp_path, capsys):
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(
        json.dumps({"entries": {"old": {"case_id": "old", "model": "m"}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    before = ledger_path.read_bytes()

    assert trace_lineage.main(["--case-id", "old", "--ledger", str(ledger_path), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["matches"][0]["propagation"]["depth"] == 0
    assert ledger_path.read_bytes() == before

    assert trace_lineage.main(["--case-id", "missing", "--ledger", str(ledger_path)]) == 2
    assert "未找到匹配条目" in capsys.readouterr().out
    assert ledger_path.read_bytes() == before


def test_trace_lineage_markdown_includes_downstream_batch(tmp_path, capsys):
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(
        json.dumps({"entries": {
            "m::a": {"case_id": "a", "model": "m", "failure_observations": [
                observation("a", "r1", "b1", "2026-11-30 10:00:00")
            ]},
            "m::b": {"case_id": "b", "model": "m", "failure_observations": [
                observation("b", "r2", "b2", "2026-11-30 10:00:01")
            ]},
        }}, ensure_ascii=False),
        encoding="utf-8",
    )

    assert trace_lineage.main(["--case-id", "a", "--ledger", str(ledger_path), "--scope", "m"]) == 0
    text = capsys.readouterr().out
    assert "下游用例：`b`" in text
    assert "下游批次：`b2`" in text
    assert "检测延迟：`1000` ms" in text


def test_batch_id_flows_from_environment_to_config_and_result(monkeypatch):
    monkeypatch.setenv("AQG_BATCH_ID", "batch-env")
    config = RunConfig(dataset="cases/smoke.jsonl", dry_run=True)
    assert config.batch_id == "batch-env"
    assert config.metadata()["batch_id"] == "batch-env"
    result = EvalResult(
        case_id="c", category="x", passed=False, strict_passed=False,
        risk_level="high", judge_layer="rule", batch_id="batch-env",
    )
    assert result.model_dump()["batch_id"] == "batch-env"
    assert EvalResult.model_validate(result.model_dump()).batch_id == "batch-env"


def test_child_env_explicitly_sets_batch_id():
    import run_batch

    env = run_batch.child_env({"name": "m", "model": "m", "base_url": "u"}, require_key=False, batch_id="batch-1")
    assert env["AQG_BATCH_ID"] == "batch-1"


@pytest.mark.parametrize("value", [None, "", "none"])
def test_unusable_failure_reasons_do_not_create_signature(value):
    assert failure_signature("category", value, "generation") is None
