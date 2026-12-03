"""C25 --swap-harness：同 case／同模型换脚手架的离线归因与判定翻转率测试。"""
import copy
import json
from pathlib import Path

from drift_check import main, swap_compare


def digest(char: str) -> str:
    return "sha256:" + char * 64


def fingerprint(**overrides) -> dict:
    fields = {
        "scaffold": "a",
        "prompt": "b",
        "tools": "c",
        "retry_policy": "d",
        "model_version": "e",
    }
    fields.update(overrides)
    return {
        "schema_version": 1,
        **{name: {"digest": digest(value)} for name, value in fields.items()},
    }


def summary(run_id="run-a", **overrides) -> dict:
    base = {
        "run_id": run_id,
        "model": "same-model",
        "model_version": "same-version",
        "judge_model": "same-judge",
        "dataset_hash": "d" * 64,
        "total_cases": 3,
        "standard_pass": 3,
        "strict_pass": 3,
        "harness_fingerprint": fingerprint(),
    }
    base.update(overrides)
    return base


def result_row(case_id, run_id="run-a", strict=True, passed=True, **overrides) -> dict:
    payload = {
        "case_id": case_id,
        "category": "tool",
        "passed": passed,
        "strict_passed": strict,
        "risk_level": "low",
        "judge_layer": "rule",
        "fail_reason": "None",
        "data_valid": True,
        "run_id": run_id,
        "model": "same-model",
    }
    payload.update(overrides)
    return {"result": payload}


def pass_rows(run_id, case_ids):
    return [result_row(case_id, run_id=run_id) for case_id in case_ids]


def write_run(tmp_path, name, summary_payload, rows):
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    summary_path = run_dir / "summary.json"
    summary_path.write_text(json.dumps(summary_payload, ensure_ascii=False), encoding="utf-8")
    results_path = summary_path.with_name("results.jsonl")
    results_path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    return summary_path, results_path


def valid_swap_payloads():
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    baseline_rows = pass_rows("run-a", ["c1", "c2", "c3"])
    current_rows = [
        result_row("c1", run_id="run-b"),
        result_row("c2", run_id="run-b", strict=False),
        result_row("c3", run_id="run-b"),
    ]
    return baseline, current, baseline_rows, current_rows


def test_swap_reports_strict_decision_flip_rate(tmp_path):
    baseline, current, baseline_rows, current_rows = valid_swap_payloads()
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, baseline_rows)
    current_path, current_results = write_run(tmp_path, "b", current, current_rows)

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )

    assert report["mode"] == "swap-harness"
    assert report["attribution_valid"] is True
    assert report["action_required"] is False
    assert report["backfilled_fingerprints"] is False
    assert report["fingerprint_summary"]["scaffold"]["changed"] is True
    assert all(not report["fingerprint_summary"][field]["changed"]
               for field in ("prompt", "tools", "retry_policy", "model_version"))
    flip = report["decision_flip"]
    assert flip["paired_cases"] == 3
    assert flip["strict_flip_count"] == 1
    assert flip["strict_flip_rate"] == 33.33
    assert flip["strict_pass_to_fail"] == ["c2"]
    assert flip["strict_fail_to_pass"] == []
    assert report["verdict"] == "同案判定可翻转"


def test_swap_main_discovers_sibling_results_and_emits_json(tmp_path, capsys):
    baseline, current, baseline_rows, current_rows = valid_swap_payloads()
    current["strict_pass"] = 2
    baseline_path, _ = write_run(tmp_path, "a", baseline, baseline_rows)
    current_path, _ = write_run(tmp_path, "b", current, current_rows)

    exit_code = main([
        "--baseline", str(baseline_path), "--current", str(current_path),
        "--swap-harness", "--json",
    ])
    report = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert report["decision_flip"]["paired_cases"] == 3
    assert report["decision_flip"]["strict_flip_count"] == 1
    assert report["failure_reasons"] == []


def test_identical_harness_is_not_a_swap_experiment(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b")
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1"]))
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1"]))

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert report["action_required"] is True
    assert any("不是换脚手架实验" in reason for reason in report["failure_reasons"])


def test_missing_fingerprint_fails_closed_without_backfill(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    del baseline["harness_fingerprint"]
    baseline_copy = copy.deepcopy(baseline)
    current_copy = copy.deepcopy(current)
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1"]))
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1"]))

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert report["action_required"] is True
    assert any("历史产物" in reason and "不得回填" in reason for reason in report["failure_reasons"])
    assert "harness_fingerprint" not in baseline
    assert baseline == baseline_copy
    assert current == current_copy
    assert report["backfilled_fingerprints"] is False


def test_corrupt_fingerprint_fails_closed_without_result_parsing(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    current["harness_fingerprint"]["scaffold"]["digest"] = "sha256:not-hex"
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1"]))
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1"]))

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert report["decision_flip"]["paired_cases"] == 0
    assert any("损坏" in reason for reason in report["failure_reasons"])


def test_non_scaffold_fingerprint_conflict_blocks_attribution(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f", tools="9"))
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1"]))
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1"]))

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert report["non_scaffold_conflicts"] == ["tools"]
    assert any("混杂" in reason for reason in report["failure_reasons"])


def test_identity_change_is_not_same_case_same_model(tmp_path):
    baseline = summary()
    current = summary(
        run_id="run-b", model="other-model", judge_model="other-judge",
        harness_fingerprint=fingerprint(scaffold="f"),
    )
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1"]))
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1"]))

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert {item["field"] for item in report["identity_changes"]} == {"model", "judge_model"}
    assert report["decision_flip"]["paired_cases"] == 0


def test_missing_case_results_fail_closed_instead_of_using_aggregate_only(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    baseline_path, _ = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1"]))
    current_dir = tmp_path / "b"
    current_dir.mkdir()
    current_path = current_dir / "summary.json"
    current_path.write_text(json.dumps(current), encoding="utf-8")

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_path.with_name("results.jsonl"),
        current_results=current_path.with_name("results.jsonl"),
    )
    assert report["attribution_valid"] is False
    assert any("缺少 results.jsonl" in reason for reason in report["failure_reasons"])
    assert report["decision_flip"]["strict_flip_rate"] is None


def test_duplicate_and_malformed_result_rows_fail_closed(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    baseline["total_cases"] = current["total_cases"] = 1
    baseline_path, baseline_results = write_run(
        tmp_path, "a", baseline,
        pass_rows("run-a", ["c1"]) + pass_rows("run-a", ["c1"]),
    )
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1"]))

    duplicate_report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert any("重复" in reason for reason in duplicate_report["failure_reasons"])

    corrupt_results = tmp_path / "corrupt-results.jsonl"
    corrupt_results.write_text("not-json\n", encoding="utf-8")
    corrupt_report = swap_compare(
        baseline, current,
        baseline_results=corrupt_results, current_results=current_results,
    )
    assert any("非法" in reason for reason in corrupt_report["failure_reasons"])


def test_environment_and_untrusted_cases_are_not_counted_as_flips(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    baseline["total_cases"] = current["total_cases"] = 2
    baseline_rows = [
        result_row("c1", run_id="run-a"),
        result_row("c2", run_id="run-a", strict=False, data_valid=False),
    ]
    current_rows = pass_rows("run-b", ["c1", "c2"])
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, baseline_rows)
    current_path, current_results = write_run(tmp_path, "b", current, current_rows)

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is True
    assert report["decision_flip"] == {
        "paired_cases": 1,
        "strict_flip_count": 0,
        "strict_flip_rate": 0.0,
        "strict_pass_to_fail": [],
        "strict_fail_to_pass": [],
        "standard_flip_count": 0,
        "baseline_comparable_cases": 1,
        "current_comparable_cases": 2,
        "excluded_baseline_cases": ["c2"],
        "excluded_current_cases": [],
        "cases": {"c1": {"baseline": {"strict": True, "standard": True},
                         "current": {"strict": True, "standard": True},
                         "strict_flipped": False, "standard_flipped": False}},
    }


def test_no_comparable_case_fails_closed(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    baseline["total_cases"] = current["total_cases"] = 1
    baseline_path, baseline_results = write_run(
        tmp_path, "a", baseline,
        [result_row("c1", run_id="run-a", failure_class="unknown")],
    )
    current_path, current_results = write_run(
        tmp_path, "b", current,
        [result_row("c1", run_id="run-b", failure_class="precondition_failed")],
    )

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert any("没有可配对的可信判定" in reason for reason in report["failure_reasons"])


def test_result_case_sets_must_match(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    baseline["total_cases"] = current["total_cases"] = 2
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1", "c2"]))
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1", "c3"]))

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert any("用例集合不一致" in reason for reason in report["failure_reasons"])


def test_result_run_or_model_mismatch_is_rejected(tmp_path):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f"))
    baseline["total_cases"] = current["total_cases"] = 1
    baseline_path, baseline_results = write_run(
        tmp_path, "a", baseline, [result_row("c1", run_id="wrong-run")]
    )
    current_path, current_results = write_run(
        tmp_path, "b", current, [result_row("c1", run_id="run-b")]
    )

    report = swap_compare(
        baseline, current,
        baseline_results=baseline_results, current_results=current_results,
    )
    assert report["attribution_valid"] is False
    assert any("run_id" in reason for reason in report["failure_reasons"])


def test_swap_text_output_exposes_rate_and_conflict(tmp_path, capsys):
    baseline = summary()
    current = summary(run_id="run-b", harness_fingerprint=fingerprint(scaffold="f", tools="9"))
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, pass_rows("run-a", ["c1"]))
    current_path, current_results = write_run(tmp_path, "b", current, pass_rows("run-b", ["c1"]))

    exit_code = main([
        "--baseline", str(baseline_path), "--current", str(current_path),
        "--swap-harness",
        "--baseline-results", str(baseline_results), "--current-results", str(current_results),
    ])
    output = capsys.readouterr().out
    assert exit_code == 1
    assert "换 Harness 实验" in output
    assert "失败关闭" in output
    assert "混杂" in output


def test_normal_drift_mode_still_uses_existing_compare_contract(tmp_path):
    baseline, current, baseline_rows, current_rows = valid_swap_payloads()
    current["harness_fingerprint"] = fingerprint()
    baseline["strict_pass"] = 3
    current["strict_pass"] = 0
    baseline["standard_pass"] = 3
    current["standard_pass"] = 0
    baseline_path, baseline_results = write_run(tmp_path, "a", baseline, baseline_rows)
    current_path, current_results = write_run(tmp_path, "b", current, current_rows)

    assert main([
        "--baseline", str(baseline_path), "--current", str(current_path),
    ]) == 1
