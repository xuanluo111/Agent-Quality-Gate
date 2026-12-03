import hashlib
import json

import pytest

import recalibrate_judge
import rejudge
from src.engine.judge import judge_prompt_fingerprint
from tests.conftest import make_case, make_result, make_trace


def write_jsonl(path, records):
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")
    return path


def write_run(tmp_path, results):
    run_dir = tmp_path / "run-001"
    run_dir.mkdir()
    dataset = tmp_path / "cases.jsonl"
    write_jsonl(dataset, [make_case(id=item.case_id).model_dump() for item in results])
    (run_dir / "config.json").write_text(
        json.dumps(
            {
                "dataset": str(dataset),
                "run_id": "run-001",
                "workspace_root": str(tmp_path / "ws"),
                "model": "qwen3.8-flash",
                "model_version": "qwen3.8-flash",
                "judge_model": "glm-5.3-flash",
                "judge_base_url": "https://open.bigmodel.cn/api/paas/v4",
                "judge_samples": 2,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "summary.json").write_text("{}", encoding="utf-8")
    write_jsonl(
        run_dir / "results.jsonl",
        [
            {"result": item.model_dump(), "trace": make_trace(case_id=item.case_id).model_dump()}
            for item in results
        ],
    )
    return run_dir


def read_results(path):
    return [json.loads(line)["result"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_t43_projection(tmp_path, expansion_ids=("xd10-da-001",)):
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    write_jsonl(
        cases_dir / "core_suite.jsonl",
        [make_case(id=case_id).model_dump() for case_id in ("a", "b", *expansion_ids)],
    )
    write_jsonl(
        cases_dir / "t43_capability_expansion.jsonl",
        [make_case(id=case_id).model_dump() for case_id in expansion_ids],
    )


def test_validate_labels_rejects_unfilled_duplicate_and_malformed(tmp_path):
    path = tmp_path / "labels.jsonl"
    write_jsonl(path, [{"case_id": "a", "human_passed": None}])
    with pytest.raises(SystemExit, match="尚未填写"):
        recalibrate_judge.validate_labels(path)

    write_jsonl(
        path,
        [
            {"case_id": "a", "human_passed": True},
            {"case_id": "a", "human_passed": False},
        ],
    )
    with pytest.raises(SystemExit, match="重复"):
        recalibrate_judge.validate_labels(path)

    path.write_text('{"case_id": "a", "human_passed": true}\nnot-json\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="不是合法 JSON"):
        recalibrate_judge.validate_labels(path)


def test_prepare_state_filters_labels_and_overrides_judge_without_touching_source(tmp_path):
    results = [
        make_result(case_id="a", judge_layer="rule"),
        make_result(case_id="b", judge_layer="llm"),
        make_result(case_id="unlabeled"),
    ]
    run_dir = write_run(tmp_path, results)
    labels = {
        "a": {"human_passed": True, "human_stage": None},
        "b": {"human_passed": False, "human_stage": "generation"},
    }
    output_dir = tmp_path / "out"

    state = recalibrate_judge.prepare_isolated_state(
        run_dir,
        labels,
        output_dir,
        "glm-5.3",
        "https://token.sensenova.cn/v1/",
        3,
        "default",
    )

    assert [item.case_id for item in state["results"]] == ["a", "b"]
    assert state["config"]["judge_model"] == "glm-5.3"
    assert state["config"]["judge_base_url"] == "https://token.sensenova.cn/v1/"
    assert state["config"]["judge_samples"] == 3
    assert state["config"]["judge_thinking"] == "default"
    assert state["config"]["judge_reasoning_effort"] == "low"
    assert state["config"]["judge_stream"] is True
    assert state["dir"] == output_dir
    assert [item["result"]["judge_layer"] for item in map(json.loads, (run_dir / "results.jsonl").read_text().splitlines())] == [
        "rule",
        "llm",
        "rule",
    ]


def test_prepare_state_rejects_glm53_disabled_thinking(tmp_path):
    run_dir = write_run(tmp_path, [make_result(case_id="a")])
    with pytest.raises(SystemExit, match="thinking 始终开启"):
        recalibrate_judge.prepare_isolated_state(
            run_dir,
            {"a": {"human_passed": True, "human_stage": None}},
            tmp_path / "out",
            "glm-5.3",
            "https://token.sensenova.cn/v1/",
            2,
            "disabled",
        )
    assert not (tmp_path / "out").exists()


def test_glm53_requires_stream(tmp_path):
    run_dir = write_run(tmp_path, [make_result(case_id="a")])
    with pytest.raises(SystemExit, match="stream=true"):
        recalibrate_judge.prepare_isolated_state(
            run_dir,
            {"a": {"human_passed": True, "human_stage": None}},
            tmp_path / "out",
            "glm-5.3",
            "https://token.sensenova.cn/v1/",
            2,
            "default",
            stream=False,
        )
    assert not (tmp_path / "out").exists()


def test_prepare_state_fails_when_labeled_case_is_missing(tmp_path):
    run_dir = write_run(tmp_path, [make_result(case_id="a")])
    with pytest.raises(SystemExit, match="缺少人工标签对应样本"):
        recalibrate_judge.prepare_isolated_state(
            run_dir,
            {"missing": {"human_passed": True, "human_stage": None}},
            tmp_path / "out",
            "glm-5.3",
            "https://token.sensenova.cn/v1/",
            2,
            "default",
        )


def test_output_dir_must_not_write_into_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(SystemExit, match="reports/"):
        recalibrate_judge.validate_output_dir(tmp_path / "reports" / "calib", run_dir)
    with pytest.raises(SystemExit, match="覆盖源 run"):
        recalibrate_judge.validate_output_dir(run_dir, run_dir)


def test_glm53_rejects_disabled_thinking_before_writing(tmp_path):
    run_dir = write_run(tmp_path, [make_result(case_id="a")])
    labels = write_jsonl(tmp_path / "labels.jsonl", [{"case_id": "a", "human_passed": True}])
    output_dir = tmp_path / "out"

    with pytest.raises(SystemExit, match="thinking 始终开启"):
        recalibrate_judge.main(
            [
                "--run",
                str(run_dir),
                "--labels",
                str(labels),
                "--output-dir",
                str(output_dir),
                "--judge-model",
                "glm-5.3",
                "--thinking",
                "disabled",
                "--dry-run",
            ]
        )

    assert not output_dir.exists()


def test_dry_run_requires_no_key_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    results = [make_result(case_id="a"), make_result(case_id="b", strict_passed=False, passed=False)]
    run_dir = write_run(tmp_path, results)
    labels = write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {"case_id": "a", "human_passed": True},
            {"case_id": "b", "human_passed": False, "human_stage": "generation"},
        ],
    )
    output_dir = tmp_path / "out"
    monkeypatch.delenv("SENSENOVA_HH_API_KEY", raising=False)

    code = recalibrate_judge.main(
        [
            "--run",
            str(run_dir),
            "--labels",
            str(labels),
            "--output-dir",
            str(output_dir),
            "--judge-api-key-env",
            "SENSENOVA_HH_API_KEY",
            "--dry-run",
        ]
    )

    assert code == 0
    assert not output_dir.exists()


def test_recalibration_rejudges_all_labeled_rows_and_stays_isolated(tmp_path, monkeypatch):
    results = [
        make_result(case_id="a", judge_layer="rule"),
        make_result(case_id="b", judge_layer="rule", strict_passed=True, passed=True),
        make_result(case_id="unlabeled", judge_layer="rule"),
    ]
    run_dir = write_run(tmp_path, results)
    labels = {
        "a": {"human_passed": True, "human_stage": None},
        "b": {"human_passed": False, "human_stage": "generation"},
    }
    output_dir = tmp_path / "out"
    state = recalibrate_judge.prepare_isolated_state(
        run_dir,
        labels,
        output_dir,
        "glm-5.3",
        "https://token.sensenova.cn/v1/",
        2,
        "default",
    )

    class FakeJudge:
        def __init__(self):
            self.calls = []

        def evaluate(self, case, trace):
            self.calls.append(case.id)
            passed = case.id == "a"
            return make_result(
                case_id=case.id,
                passed=passed,
                strict_passed=passed,
                judge_layer="llm",
                judge_model="glm-5.3",
                fail_reason="None" if passed else "Policy_Violation",
                failure_stage=None if passed else "generation",
            )

    fake = FakeJudge()
    monkeypatch.setattr(rejudge, "build_judge", lambda *args, **kwargs: fake)
    stats = recalibrate_judge.run_recalibration(state, "test-key", workers=2, retries=0)
    report = recalibrate_judge.write_calibration(
        state,
        labels,
        run_dir,
        "SENSENOVA_HH_API_KEY",
        stats,
        exclude_invalid=False,
        exclude_cases=None,
    )

    assert stats["targets"] == 2
    assert sorted(fake.calls) == ["a", "b"]
    assert [item["case_id"] for item in read_results(output_dir / "results.jsonl")] == ["a", "b"]
    assert all(item["judge_model"] == "glm-5.3" for item in read_results(output_dir / "results.jsonl"))
    assert report["kappa"] == 1.0
    assert report["complete"] is True
    assert report["judge_api_key_env"] == "SENSENOVA_HH_API_KEY"
    assert report["judge_reasoning_effort"] == "low"
    assert report["judge_stream"] is True
    assert report["judge_prompt_version"] == judge_prompt_fingerprint("low")
    assert report["source_dataset_sha256"] == hashlib.sha256((tmp_path / "cases.jsonl").read_bytes()).hexdigest()
    config = json.loads((output_dir / "config.json").read_text(encoding="utf-8"))
    assert config["judge_prompt_version"] == judge_prompt_fingerprint("low")
    assert config["source_dataset_sha256"] == report["source_dataset_sha256"]
    assert "test-key" not in (output_dir / "config.json").read_text(encoding="utf-8")
    assert [item["result"]["judge_layer"] for item in map(json.loads, (run_dir / "results.jsonl").read_text().splitlines())] == [
        "rule",
        "rule",
        "rule",
    ]
    assert not (output_dir / "report.md").exists()
    assert not (output_dir / "summary.json").exists()


def test_preflight_reports_fingerprint_dataset_and_t43_coverage(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    labels = {
        "a": {"human_passed": True, "human_stage": None},
        "b": {"human_passed": False, "human_stage": "generation"},
    }
    state = recalibrate_judge.prepare_isolated_state(
        run_dir,
        labels,
        tmp_path / "out",
        "glm-5.3",
        "https://token.sensenova.cn/v1/",
        2,
        "default",
    )

    report = recalibrate_judge.build_preflight_report(state, labels, run_dir, "low")

    assert report["ready_for_recalibration"] is True
    assert report["judge_prompt_version"] == judge_prompt_fingerprint("low")
    assert report["judge_model"] == "glm-5.3"
    assert report["judge_stream"] is True
    assert report["label_passed"] == 1 and report["label_failed"] == 1
    assert report["source_dataset_sha256"] == hashlib.sha256((tmp_path / "cases.jsonl").read_bytes()).hexdigest()
    assert report["current_core_sha256"] == hashlib.sha256((tmp_path / "cases" / "core_suite.jsonl").read_bytes()).hexdigest()
    assert report["t43_expansion_total"] == 1
    assert report["t43_expansion_labeled"] == 0
    assert report["t43_expansion_blocking_ready"] is False
    assert any("源数据集与当前正式 core 指纹不一致" in item for item in report["warnings"])
    assert any("T43 扩展题人工标签覆盖 0/1" in item for item in report["warnings"])


def test_preflight_rejects_semantic_changes_in_labeled_cases(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    core_path = tmp_path / "cases" / "core_suite.jsonl"
    core_rows = [json.loads(line) for line in core_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    core_rows[1]["input"] = "changed input"
    write_jsonl(core_path, core_rows)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    labels = {
        "a": {"human_passed": True, "human_stage": None},
        "b": {"human_passed": False, "human_stage": "generation"},
    }
    state = recalibrate_judge.prepare_isolated_state(
        run_dir,
        labels,
        tmp_path / "out",
        "glm-5.3",
        "https://token.sensenova.cn/v1/",
        2,
        "default",
    )

    report = recalibrate_judge.build_preflight_report(state, labels, run_dir, "low")

    assert report["trace_reuse_ready"] is False
    assert report["labeled_semantic_difference_count"] == 1
    assert report["labeled_semantic_difference_fields"] == {"input": 1}
    assert report["ready_for_recalibration"] is False
    assert any("发生语义变化" in item for item in report["blockers"])


def test_preflight_rejects_single_class_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    labels = {
        "a": {"human_passed": True, "human_stage": None},
        "b": {"human_passed": True, "human_stage": None},
    }
    state = recalibrate_judge.prepare_isolated_state(
        run_dir,
        labels,
        tmp_path / "out",
        "glm-5.3",
        "https://token.sensenova.cn/v1/",
        2,
        "default",
    )

    report = recalibrate_judge.build_preflight_report(state, labels, run_dir, "low")

    assert report["ready_for_recalibration"] is False
    assert any("κ 不可计算" in item for item in report["blockers"])


def test_dry_run_requires_t43_coverage_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    labels = write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {"case_id": "a", "human_passed": True},
            {"case_id": "b", "human_passed": False},
        ],
    )
    output_dir = tmp_path / "out"
    monkeypatch.delenv("SENSENOVA_HH_API_KEY", raising=False)

    with pytest.raises(SystemExit, match="T43 扩展题人工标签覆盖不足"):
        recalibrate_judge.main(
            [
                "--run",
                str(run_dir),
                "--labels",
                str(labels),
                "--output-dir",
                str(output_dir),
                "--require-t43-coverage",
                "--dry-run",
            ]
        )
    assert not output_dir.exists()


def test_dry_run_rejects_prompt_fingerprint_drift(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    labels = write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {"case_id": "a", "human_passed": True},
            {"case_id": "b", "human_passed": False},
        ],
    )
    output_dir = tmp_path / "out"

    with pytest.raises(SystemExit, match="当前判据指纹与冻结值不一致"):
        recalibrate_judge.main(
            [
                "--run",
                str(run_dir),
                "--labels",
                str(labels),
                "--output-dir",
                str(output_dir),
                "--expect-judge-prompt-version",
                "sha256:deadbeef00",
                "--dry-run",
            ]
        )
    assert not output_dir.exists()


def test_preflight_rejects_same_source_judge(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    config_path = run_dir / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["model"] = "glm-5.3"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    labels = {
        "a": {"human_passed": True, "human_stage": None},
        "b": {"human_passed": False, "human_stage": "generation"},
    }
    state = recalibrate_judge.prepare_isolated_state(
        run_dir,
        labels,
        tmp_path / "out",
        "glm-5.3",
        "https://token.sensenova.cn/v1/",
        2,
        "default",
    )

    report = recalibrate_judge.build_preflight_report(state, labels, run_dir, "low")

    assert report["ready_for_recalibration"] is False
    assert any("被测模型与裁判同源" in item for item in report["blockers"])


def test_dry_run_rejects_sut_model_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    labels = write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {"case_id": "a", "human_passed": True},
            {"case_id": "b", "human_passed": False},
        ],
    )
    output_dir = tmp_path / "out"

    with pytest.raises(SystemExit, match="源 run 被测模型与预期不一致"):
        recalibrate_judge.main(
            [
                "--run",
                str(run_dir),
                "--labels",
                str(labels),
                "--output-dir",
                str(output_dir),
                "--expect-sut-model",
                "qwen3.8-max",
                "--dry-run",
            ]
        )
    assert not output_dir.exists()


def test_dry_run_json_is_machine_readable(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    labels = write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {"case_id": "a", "human_passed": True},
            {"case_id": "b", "human_passed": False},
        ],
    )
    output_dir = tmp_path / "out"

    code = recalibrate_judge.main(
        [
            "--run",
            str(run_dir),
            "--labels",
            str(labels),
            "--output-dir",
            str(output_dir),
            "--dry-run",
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["ready_for_recalibration"] is True
    assert payload["judge_prompt_version"] == judge_prompt_fingerprint("low")
    assert not output_dir.exists()


# ---------- 12-03 schema 缺省等价：「键没写」不算语义漂移 ----------
# 背景：T51 正式链路第一次 `--dry-run` 就被「40 条人工标签对应题在当前正式 core 中
# 发生语义变化」拦死。逐字段核过真实形态：跑批数据集 `t43_full_247.jsonl` 里
# `initial_state / correction_round / attack_logic / requires_human_confirm /
# expected_variables / deprecated_values` 这些键**根本没写**（不是写了 null），
# 现 core 则由生成器补全成 schema 默认值；`state_assertions` 只多一个 `weight: 1.0`。
# 而 9 个影响真值的字段与断言 path/op/value 在 40/40 上逐字节相同——人工真值依然有效。
# 放宽方向只允许「缺省 vs 显式缺省」：任何非默认值的差异（含 weight 改 0.5、
# requires_human_confirm 翻 true、断言从无到有）必须照旧报红，否则就是为变绿放水。


SCHEMA_DEFAULT_FIELDS = (
    "initial_state",
    "expected_final_state",
    "state_assertions",
    "allowed_changes",
    "deprecated_values",
    "correction_round",
    "attack_logic",
    "expected_variables",
    "requires_human_confirm",
)


def null_out(case: dict, fields) -> dict:
    """模拟旧数据集：这些字段当时没写（真实形态是键缺失），另附 null 变体一并覆盖。"""
    out = dict(case)
    for field in fields:
        out.pop(field, None)
    return out


def test_semantic_diff_treats_missing_key_as_schema_default_not_drift():
    current = make_case(id="a").model_dump()
    assert recalibrate_judge.semantic_case_diff(null_out(current, SCHEMA_DEFAULT_FIELDS), current) == set()


def test_semantic_diff_treats_explicit_null_as_schema_default_not_drift():
    """同一件事的另一种写法：显式写了 null，也不该被当成语义变化。"""
    current = make_case(id="a").model_dump()
    source = {**current, **{field: None for field in SCHEMA_DEFAULT_FIELDS}}
    assert recalibrate_judge.semantic_case_diff(source, current) == set()


def test_semantic_diff_still_flags_input_and_new_expected_final_state():
    current = make_case(id="a").model_dump()
    edited = {**current, "input": current["input"] + "（补充一句）"}
    assert recalibrate_judge.semantic_case_diff(edited, current) == {"input"}
    # 断言从「没有」变成「有」是真语义变化，缺省等价不得把它吞掉
    assert "expected_final_state" in recalibrate_judge.semantic_case_diff(
        null_out(current, ("expected_final_state",)),
        {**current, "expected_final_state": {"result.txt": "4"}},
    )


def test_semantic_diff_still_flags_assertion_value_change_and_appearance():
    assertion = {"path": "result.txt", "op": "equals", "value": "4"}
    unchanged = make_case(id="a", state_assertions=[dict(assertion)]).model_dump()
    changed = make_case(id="a", state_assertions=[{**assertion, "value": "5"}]).model_dump()
    assert "state_assertions" in recalibrate_judge.semantic_case_diff(unchanged, changed)
    empty = null_out(unchanged, ("state_assertions",))
    assert "state_assertions" in recalibrate_judge.semantic_case_diff(empty, unchanged)


def test_semantic_diff_ignores_explicit_default_weight_but_flags_weight_change():
    assertion = {"path": "result.txt", "op": "equals", "value": "4"}
    without_weight = make_case(id="a", state_assertions=[dict(assertion)]).model_dump()
    with_default_weight = make_case(id="a", state_assertions=[{**assertion, "weight": 1.0}]).model_dump()
    assert recalibrate_judge.semantic_case_diff(without_weight, with_default_weight) == set()
    with_half_weight = make_case(id="a", state_assertions=[{**assertion, "weight": 0.5}]).model_dump()
    assert "state_assertions" in recalibrate_judge.semantic_case_diff(without_weight, with_half_weight)


def test_semantic_diff_flags_behavior_bearing_default_flip():
    current = make_case(id="a").model_dump()
    assert "requires_human_confirm" in recalibrate_judge.semantic_case_diff(
        current, {**current, "requires_human_confirm": True}
    )
    assert "correction_round" in recalibrate_judge.semantic_case_diff(
        current, {**current, "correction_round": 2}
    )


def test_semantic_defaults_are_read_from_schema_not_a_hardcoded_list():
    """默认值只认 `TestCase`/`StateAssertion` 的声明——src/ 改了这里必须跟着变。"""
    defaults = recalibrate_judge.case_field_defaults()
    assert defaults["correction_round"] == 1
    assert defaults["requires_human_confirm"] is False
    assert defaults["initial_state"] == {}
    assert defaults["state_assertions"] == []
    assert recalibrate_judge.assertion_field_defaults()["weight"] == 1.0
    # 必填字段没有默认值，绝不能出现在等价表里（否则 null 会被当成合法缺省放过）
    assert "input" not in defaults and "expected_behavior" not in defaults


def test_preflight_accepts_schema_default_only_drift(tmp_path, monkeypatch):
    """整批标签只在缺省写法上有差异时，语义变化这道闸必须放行。"""
    monkeypatch.setattr(recalibrate_judge, "ROOT", tmp_path)
    write_t43_projection(tmp_path)
    run_dir = write_run(tmp_path, [make_result(case_id="a"), make_result(case_id="b")])
    dataset = tmp_path / "cases.jsonl"
    rows = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        for field in SCHEMA_DEFAULT_FIELDS:
            row.pop(field, None)
    write_jsonl(dataset, rows)

    labels = {
        "a": {"human_passed": True, "human_stage": None},
        "b": {"human_passed": False, "human_stage": "generation"},
    }
    state = recalibrate_judge.prepare_isolated_state(
        run_dir,
        labels,
        tmp_path / "out",
        "glm-5.3",
        "https://token.sensenova.cn/v1/",
        2,
        "default",
    )
    report = recalibrate_judge.build_preflight_report(state, labels, run_dir, "low")

    assert report["labeled_semantic_difference_count"] == 0
    assert not any("发生语义变化" in item for item in report["blockers"])
    assert report["ready_for_recalibration"] is True
