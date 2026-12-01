"""drift_check 跨批次漂移核验单测（全离线，喂合成摘要）。"""
import json

from drift_check import compare, main


def _summary(**over):
    base = {
        "run_id": "run-A",
        "model": "spark-x2.5-1.7b",
        "model_version": "spark-x2.5-1.7b",
        "judge_model": "glm-4-flash",
        "dataset_hash": "a" * 64,
        "total_cases": 120,
        "standard_pass": 109,
        "strict_pass": 95,
        # C08：只有确认同一运行期 harness 的两批才可作统计比较。
        "harness_fingerprint": {
            "schema_version": 1,
            **{field: {"digest": "sha256:" + ("1" if field != "prompt" else "2") * 64}
               for field in ("scaffold", "prompt", "tools", "retry_policy", "model_version")},
        },
    }
    base.update(over)
    return base


def test_identical_batches_are_stable():
    report = compare(_summary(), _summary(run_id="run-B"))
    assert report["comparable"] is True
    assert report["verdict"] == "统计稳定"
    assert report["action_required"] is False
    assert report["metrics"]["strict"]["significant"] is False


def test_significant_regression_flagged():
    # 同一代际、同一供应商，strict 95/120 → 78/120，应当判显著劣化并要求处置。
    report = compare(_summary(), _summary(run_id="run-B", strict_pass=78))
    strict = report["metrics"]["strict"]
    assert strict["direction"] == "down"
    assert strict["significant"] is True
    assert strict["p_raw"] == strict["p"]
    assert strict["p_holm"] < report["alpha"]
    assert strict["effect_size_pp"] < 0
    assert strict["cohen_h"] < 0
    assert strict["noise_band_pp"] > 0
    assert strict["grade"] == "A"
    assert report["correction_method"] == "holm_bonferroni"
    assert report["comparison_count"] == 2
    assert report["verdict"] == "显著劣化"
    assert report["action_required"] is True
    assert any("p_holm=" in s and "显著劣化" in s for s in report["signals"])


def test_raw_significance_flipped_by_holm_is_only_a_lead():
    # 95/120 → 81/120 的原始 p≈0.041；两项 Holm 校正后≈0.082，不能触发处置。
    report = compare(_summary(), _summary(run_id="run-B", strict_pass=81))
    strict = report["metrics"]["strict"]
    assert strict["p_raw"] < report["alpha"]
    assert strict["p_holm"] >= report["alpha"]
    assert strict["correction_flipped"] is True
    assert strict["significant"] is False
    assert strict["grade"] == "B"
    assert report["verdict"] == "统计稳定"
    assert report["action_required"] is False
    assert not any("显著劣化" in s for s in report["signals"])
    assert any("校正后未证实" in s and "不触发漂移处置" in s for s in report["signals"])


def test_small_wobble_not_significant():
    # 只差 2 条（95→97/120）不该被读成趋势。
    report = compare(_summary(), _summary(strict_pass=97, standard_pass=111))
    assert report["metrics"]["strict"]["significant"] is False
    assert report["verdict"] == "统计稳定"


def test_provider_change_detected_and_blocks():
    report = compare(_summary(), _summary(judge_model="glm-5", run_id="run-B"))
    fields = {c["field"] for c in report["provider_changes"]}
    assert "judge_model" in fields
    assert report["verdict"] == "供应商变更"
    assert report["action_required"] is True


def test_generation_breakpoint_is_not_comparable_and_not_a_regression():
    # 换代（dataset_hash 变）时不算显著漂移，即便比率大跌也只判“跨代不可比”。
    report = compare(_summary(), _summary(dataset_hash="b" * 64, strict_pass=70))
    assert report["comparable"] is False
    assert report["generation_breakpoint"] is True
    assert report["metrics"]["strict"]["significant"] is False
    assert report["verdict"] == "跨代不可比"
    assert report["action_required"] is True


def test_significant_improvement_direction():
    report = compare(_summary(), _summary(strict_pass=115, standard_pass=119))
    assert report["metrics"]["strict"]["direction"] == "up"
    assert report["metrics"]["strict"]["significant"] is True


def test_main_exit_code_and_json(tmp_path):
    baseline = tmp_path / "a.json"
    current = tmp_path / "b.json"
    baseline.write_text(json.dumps(_summary()), encoding="utf-8")
    current.write_text(json.dumps(_summary(strict_pass=95)), encoding="utf-8")
    # 稳定：退出 0；文本同时披露校正前后与效应量，不只报原始 p。
    assert main(["--baseline", str(baseline), "--current", str(current)]) == 0
    # 劣化：退出 1
    current.write_text(json.dumps(_summary(strict_pass=70)), encoding="utf-8")
    assert main(["--baseline", str(baseline), "--current", str(current), "--json"]) == 1


def test_text_output_shows_corrected_evidence(monkeypatch, capsys):
    import drift_check

    monkeypatch.setattr(drift_check, "load_summary", lambda path: _summary())
    assert main(["--baseline", "a.json", "--current", "b.json"]) == 0
    output = capsys.readouterr().out
    assert "p_raw=1.0 p_holm=1.0" in output
    assert "效应=+0.00pp 噪声带=" in output
    assert "强度=C" in output
