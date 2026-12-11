import json

from calibrate_judge import (
    bootstrap_kappa_ci,
    calibrate,
    cohens_kappa,
    confusion,
    load_judgements,
    load_labels,
    main,
    render_text,
)


def write_jsonl(path, records):
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")
    return path


def labels_fixture():
    return {
        "pass-ok": {"human_passed": True, "human_stage": None},
        "fail-missed": {"human_passed": False, "human_stage": "generation"},
        "fail-caught": {"human_passed": False, "human_stage": "validation"},
    }


def judgements_fixture():
    return {
        "pass-ok": {"judge_passed": True, "judge_stage": None},
        "fail-missed": {"judge_passed": True, "judge_stage": None},
        "fail-caught": {"judge_passed": False, "judge_stage": "validation"},
    }


def test_confusion_counts_against_human_labels():
    pairs = [(True, True), (True, False), (False, False), (False, True)]
    assert confusion(pairs) == {"tp": 1, "tn": 1, "fp": 1, "fn": 1}


def test_miss_and_false_alarm_rates_use_the_right_denominator():
    report = calibrate(labels_fixture(), judgements_fixture())
    assert report["matched"] == 3
    assert report["confusion"] == {"tp": 1, "tn": 1, "fp": 1, "fn": 0}
    # 人工判失败 2 条，机器放过 1 条 -> 漏判 50%
    assert report["miss_rate"] == 50.0
    # 人工判通过 1 条，机器没有误伤 -> 0%
    assert report["false_alarm_rate"] == 0.0
    assert report["observed_agreement"] == 66.67


def test_false_alarm_rate_counts_judge_failures_on_human_passed_samples():
    labels = {"a": {"human_passed": True, "human_stage": None}, "b": {"human_passed": True, "human_stage": None}}
    judgements = {
        "a": {"judge_passed": False, "judge_stage": "generation"},
        "b": {"judge_passed": True, "judge_stage": None},
    }
    report = calibrate(labels, judgements)
    assert report["false_alarm_rate"] == 50.0
    assert report["miss_rate"] is None


def test_stage_agreement_is_grouped_by_human_stage():
    report = calibrate(labels_fixture(), judgements_fixture())
    rows = {row["stage"]: row for row in report["stage_agreement"]}
    assert rows["validation"]["agree"] == 1
    assert rows["validation"]["stage_accuracy"] == 100.0
    assert rows["generation"]["stage_accuracy"] == 0.0


def test_cohens_kappa_matches_hand_computation():
    # observed = 2/3, expected = 2/3*1/3 + 1/3*2/3 = 4/9 -> kappa = 0.4
    assert cohens_kappa([(True, True), (True, False), (False, False)]) == 0.4


def test_cohens_kappa_is_none_when_undefined():
    assert cohens_kappa([]) is None
    assert cohens_kappa([(True, True), (True, True)]) is None


def test_loaders_accept_wrapped_and_flat_records(tmp_path):
    labels_path = write_jsonl(
        tmp_path / "labels.jsonl",
        [{"case_id": "c1", "human_passed": False, "human_stage": "Generation"}, {"not_a_case": 1}],
    )
    results_path = write_jsonl(
        tmp_path / "results.jsonl",
        [{"result": {"case_id": "c1", "strict_passed": True, "failure_stage": None}}, {"case_id": "c2", "passed": True}],
    )
    labels = load_labels(labels_path)
    judgements = load_judgements(results_path)
    assert labels == {"c1": {"human_passed": False, "human_stage": "generation"}}
    assert set(judgements) == {"c1", "c2"}
    assert judgements["c2"]["judge_passed"] is True


def test_unmatched_cases_are_reported(tmp_path):
    labels_path = write_jsonl(tmp_path / "labels.jsonl", [{"case_id": "only-label", "human_passed": True}])
    results_path = write_jsonl(tmp_path / "results.jsonl", [{"case_id": "only-result", "strict_passed": True}])
    report = calibrate(load_labels(labels_path), load_judgements(results_path))
    assert report["matched"] == 0
    assert report["unmatched_labels"] == ["only-label"]
    assert report["unmatched_results"] == ["only-result"]


def test_render_text_contains_rates_and_matrix():
    text = render_text(calibrate(labels_fixture(), judgements_fixture()))
    assert "混淆矩阵" in text
    assert "漏判率" in text and "50.0%" in text
    assert "Cohen's kappa" in text


def test_main_writes_json_and_returns_zero(tmp_path):
    labels_path = write_jsonl(
        tmp_path / "labels.jsonl",
        [{"case_id": "c1", "human_passed": True}, {"case_id": "c2", "human_passed": False}],
    )
    results_path = write_jsonl(
        tmp_path / "results.jsonl",
        [{"case_id": "c1", "strict_passed": True}, {"case_id": "c2", "strict_passed": False}],
    )
    output = tmp_path / "calibration.json"
    code = main(["--labels", str(labels_path), "--results", str(results_path), "--output", str(output), "--json"])
    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["matched"] == 2
    assert payload["confusion"] == {"tp": 1, "tn": 1, "fp": 0, "fn": 0}


def test_main_returns_one_when_nothing_matched(tmp_path):
    labels_path = write_jsonl(tmp_path / "labels.jsonl", [{"case_id": "a", "human_passed": True}])
    results_path = write_jsonl(tmp_path / "results.jsonl", [{"case_id": "b", "strict_passed": True}])
    assert main(["--labels", str(labels_path), "--results", str(results_path)]) == 1


def test_load_judgements_reads_data_valid_flag(tmp_path):
    results_path = write_jsonl(
        tmp_path / "results.jsonl",
        [
            {"result": {"case_id": "truncated", "strict_passed": False, "data_valid": False}},
            {"case_id": "flat_valid", "passed": True, "data_valid": True},
            {"case_id": "legacy_no_flag", "strict_passed": True},
        ],
    )
    judgements = load_judgements(results_path)
    assert judgements["truncated"]["data_valid"] is False
    assert judgements["flat_valid"]["data_valid"] is True
    # 平铺旧记录缺字段时视为有效，不能被误剔除
    assert judgements["legacy_no_flag"]["data_valid"] is True


def test_exclude_invalid_drops_truncated_samples_from_metrics(tmp_path):
    labels = {
        "ok": {"human_passed": True, "human_stage": None},
        "truncated-fail": {"human_passed": True, "human_stage": None},
    }
    judgements = {
        "ok": {"judge_passed": True, "judge_stage": None, "data_valid": True},
        "truncated-fail": {"judge_passed": False, "judge_stage": None, "data_valid": False},
    }
    kept = calibrate(labels, judgements)
    assert kept["matched"] == 2
    assert kept["false_alarm_rate"] == 50.0

    filtered = calibrate(labels, judgements, exclude_invalid=True)
    assert filtered["matched"] == 1
    assert filtered["excluded_invalid"] == ["truncated-fail"]
    assert filtered["excluded_invalid_count"] == 1
    assert filtered["false_alarm_rate"] == 0.0
    assert filtered["confusion"] == {"tp": 1, "tn": 0, "fp": 0, "fn": 0}


def test_exclude_invalid_reports_empty_list_by_default():
    report = calibrate(labels_fixture(), judgements_fixture())
    assert report["excluded_invalid"] == []
    assert report["excluded_invalid_count"] == 0


def test_render_text_lists_excluded_invalid_samples(tmp_path):
    labels = {"bad": {"human_passed": False, "human_stage": "generation"}}
    judgements = {"bad": {"judge_passed": False, "judge_stage": None, "data_valid": False}}
    text = render_text(calibrate(labels, judgements, exclude_invalid=True))
    assert "已排除无效样本: 1 条" in text
    assert "- bad" in text


def test_main_exclude_invalid_flag_filters_metrics(tmp_path):
    labels_path = write_jsonl(
        tmp_path / "labels.jsonl",
        [{"case_id": "good", "human_passed": True}, {"case_id": "trunc", "human_passed": True}],
    )
    results_path = write_jsonl(
        tmp_path / "results.jsonl",
        [
            {"case_id": "good", "strict_passed": True, "data_valid": True},
            {"case_id": "trunc", "strict_passed": False, "data_valid": False},
        ],
    )
    output = tmp_path / "calibration.json"
    code = main(
        [
            "--labels", str(labels_path),
            "--results", str(results_path),
            "--output", str(output),
            "--json",
            "--exclude-invalid",
        ]
    )
    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["matched"] == 1
    assert payload["excluded_invalid"] == ["trunc"]
    assert payload["confusion"] == {"tp": 1, "tn": 0, "fp": 0, "fn": 0}


def test_exclude_case_drops_listed_samples_and_keeps_audit_trail():
    labels = {
        "ok": {"human_passed": True, "human_stage": None},
        "env-a": {"human_passed": False, "human_stage": "generation"},
        "env-b": {"human_passed": True, "human_stage": None},
    }
    # 环境故障但 data_valid=True：--exclude-invalid 盖不到，只能显式点名
    judgements = {
        "ok": {"judge_passed": True, "judge_stage": None, "data_valid": True},
        "env-a": {"judge_passed": False, "judge_stage": None, "data_valid": True},
        "env-b": {"judge_passed": False, "judge_stage": None, "data_valid": True},
    }
    kept = calibrate(labels, judgements)
    assert kept["matched"] == 3
    assert kept["excluded_cases"] == []

    filtered = calibrate(labels, judgements, exclude_cases=["env-a", "env-b"])
    assert filtered["matched"] == 1
    assert filtered["excluded_cases"] == ["env-a", "env-b"]
    assert filtered["excluded_cases_count"] == 2
    assert filtered["excluded_cases_missing"] == []
    # 被剔除的误伤样本不再拉高 false_alarm_rate
    assert filtered["confusion"] == {"tp": 1, "tn": 0, "fp": 0, "fn": 0}
    assert filtered["false_alarm_rate"] == 0.0


def test_exclude_case_missing_id_is_surfaced_not_silently_ignored():
    report = calibrate(labels_fixture(), judgements_fixture(), exclude_cases=["pass-ok", "typo-case"])
    assert report["excluded_cases"] == ["pass-ok"]
    assert report["excluded_cases_missing"] == ["typo-case"]


def test_exclude_case_runs_after_exclude_invalid():
    labels = {
        "trunc": {"human_passed": True, "human_stage": None},
        "env": {"human_passed": True, "human_stage": None},
    }
    judgements = {
        "trunc": {"judge_passed": False, "judge_stage": None, "data_valid": False},
        "env": {"judge_passed": False, "judge_stage": None, "data_valid": True},
    }
    report = calibrate(labels, judgements, exclude_invalid=True, exclude_cases=["trunc", "env"])
    # trunc 已被 exclude-invalid 先请出，不重复计入 excluded_cases
    assert report["excluded_invalid"] == ["trunc"]
    assert report["excluded_cases"] == ["env"]
    assert report["excluded_cases_missing"] == ["trunc"]
    assert report["matched"] == 0


def test_render_text_lists_excluded_cases():
    labels = {"env": {"human_passed": False, "human_stage": "generation"}}
    judgements = {"env": {"judge_passed": False, "judge_stage": None, "data_valid": True}}
    text = render_text(calibrate(labels, judgements, exclude_cases=["env", "ghost"]))
    assert "已显式剔除样本: 1 条（--exclude-case）" in text
    assert "- env" in text
    assert "未配对到任何样本: ghost" in text


def test_main_exclude_case_flag_repeats_and_filters(tmp_path):
    labels_path = write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {"case_id": "good", "human_passed": True},
            {"case_id": "env-1", "human_passed": False},
            {"case_id": "env-2", "human_passed": False},
        ],
    )
    results_path = write_jsonl(
        tmp_path / "results.jsonl",
        [
            {"case_id": "good", "strict_passed": True},
            {"case_id": "env-1", "strict_passed": False},
            {"case_id": "env-2", "strict_passed": False},
        ],
    )
    output = tmp_path / "calibration.json"
    code = main(
        [
            "--labels", str(labels_path),
            "--results", str(results_path),
            "--output", str(output),
            "--json",
            "--exclude-case", "env-1",
            "--exclude-case", "env-2",
        ]
    )
    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["matched"] == 1
    assert payload["excluded_cases"] == ["env-1", "env-2"]
    assert payload["confusion"] == {"tp": 1, "tn": 0, "fp": 0, "fn": 0}


def test_bootstrap_ci_brackets_point_estimate():
    pairs = [(True, True)] * 18 + [(False, False)] * 14 + [(True, False)] * 4 + [(False, True)] * 4
    ci = bootstrap_kappa_ci(pairs, n_boot=500, seed=7)
    assert ci is not None
    assert ci["low"] <= cohens_kappa(pairs) <= ci["high"]
    assert ci["n_boot"] == 500 and ci["seed"] == 7


def test_bootstrap_ci_is_none_when_every_pair_is_the_same_class():
    assert bootstrap_kappa_ci([(True, True)] * 20) is None


def test_bootstrap_ci_is_none_for_a_single_pair():
    assert bootstrap_kappa_ci([(True, False)]) is None


def test_calibrate_report_carries_kappa_ci():
    report = calibrate(labels_fixture(), judgements_fixture())
    assert "kappa_ci" in report
    assert report["kappa_ci"] is None or {"low", "high", "n_boot", "seed"} <= set(report["kappa_ci"])


def test_render_text_mentions_the_interval_or_its_absence():
    text = render_text(calibrate(labels_fixture(), judgements_fixture()))
    assert "Cohen" in text
    assert "区间" in text
