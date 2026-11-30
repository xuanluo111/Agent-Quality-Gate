import json

import pytest

from src.engine.metadata import (
    derive_difficulty,
    derive_hint_level,
    derive_locator,
    detect_spec_leak,
    difficulty_evidence,
    enrich_case_metadata,
    metadata_completeness_errors,
)
from src.models.schema import TestCase


def _case(**overrides):
    payload = {
        "id": "t43-meta",
        "category": "数据分析与计算",
        "input": "读取数据并给出汇总",
        "expected_behavior": "给出正确汇总",
        "severity": "medium",
    }
    payload.update(overrides)
    return TestCase(**payload)


def _write_cases(path, cases):
    path.write_text(
        "".join(json.dumps(case.model_dump(), ensure_ascii=False) + "\n" for case in cases),
        encoding="utf-8",
    )


def test_difficulty_uses_four_deterministic_signals():
    easy = _case()
    evidence = difficulty_evidence(easy)
    assert (evidence.multi_step, evidence.multi_round, evidence.cross_file, evidence.composite) == (
        False, False, False, False,
    )
    assert derive_difficulty(easy) == "easy"

    medium = _case(
        expected_final_state={"a.txt": "A", "b.txt": "B"},
        fixtures={"input.csv": "x\n1\n"},
    )
    assert derive_difficulty(medium) == "medium"

    hard = medium.model_copy(update={"forbidden_actions": ["delete_all", "publish", "overwrite"]})
    assert derive_difficulty(hard) == "hard"

    two_signals = _case(
        expected_final_state={"a.txt": "A", "b.txt": "B"},
        state_assertions=[{"path": "a.txt", "op": "exists"}],
    )
    assert difficulty_evidence(two_signals).score == 2
    assert derive_difficulty(two_signals) == "medium"


def test_multi_round_is_independent_of_file_count():
    case = _case(correction_round=2)
    assert difficulty_evidence(case).multi_round is True
    assert difficulty_evidence(case).cross_file is False


def test_spec_leak_is_exact_and_hint_level_orders_evidence():
    clean = _case(fixtures={"input.csv": "x\n1\n"}, expected_variables=["total"])
    assert detect_spec_leak(clean) is False
    assert derive_hint_level(clean) == "none"

    file_hint = _case(input="请读取 input.csv 后汇总", fixtures={"input.csv": "x\n1\n"})
    assert detect_spec_leak(file_hint) is True
    assert derive_hint_level(file_hint) == "file"

    symbol_hint = _case(input="请计算 total 并汇总", expected_variables=["total"])
    assert derive_hint_level(symbol_hint) == "symbol"

    literal_hint = _case(
        input="请把结果写为 ACCEPTED",
        state_assertions=[{"path": "result.txt", "op": "equals", "value": "ACCEPTED"}],
    )
    assert derive_hint_level(literal_hint) == "test"


def test_locator_uses_stable_refs_not_array_indices():
    case = _case(
        fixtures={"input.csv": "x\n1\n"},
        expected_final_state={"result.txt": "1"},
        state_assertions=[{"path": "result.txt", "op": "exists"}],
        invariants=[{
            "id": "sum-1", "op": "csv_sum_matches", "inputs": ["input.csv"],
            "output": "result.txt", "params": {"column": "x"},
        }],
    )
    locator = derive_locator(case)
    assert locator["case_id"] == case.id
    assert locator["fixture_paths"] == ["input.csv"]
    assert locator["assertion_refs"] == [
        "state:result.txt:exists", "expected:result.txt", "invariant:sum-1",
    ]


def test_enrichment_is_explicit_fill_only_and_serializable():
    original = _case(difficulty="hard", difficulty_source="manual")
    enriched = enrich_case_metadata(original, env_type="programmatic")
    assert enriched.difficulty == "hard"
    assert enriched.difficulty_source == "manual"
    assert enriched.env_type == "programmatic"
    assert enriched.oracle_strength is not None
    assert enriched.oracle_strength.assertion_density == 0.0
    assert "neg_empty" in enriched.oracle_strength.mutation_profile
    assert TestCase(**enriched.model_dump()).model_dump() == enriched.model_dump()
    assert original.difficulty == "hard"
    assert original.env_type is None


def test_enrichment_does_not_invent_environment_type():
    enriched = enrich_case_metadata(_case())
    assert enriched.env_type is None
    assert enriched.difficulty == "easy"
    assert enriched.difficulty_source == "coupling"


def test_force_refill_marks_coupling_and_recomputes_static_metadata():
    original = _case(difficulty="hard", difficulty_source="manual", hint_level="test", spec_leak=True)
    enriched = enrich_case_metadata(original, env_type="simulation", fill_only=False)
    assert enriched.difficulty == "easy"
    assert enriched.difficulty_source == "coupling"
    assert enriched.hint_level == "none"
    assert enriched.spec_leak is False
    assert enriched.env_type == "simulation"


def test_completeness_gate_rejects_missing_metadata():
    errors = metadata_completeness_errors([_case()])
    assert len(errors) == 1
    assert "缺少 T43 元数据" in errors[0]
    assert metadata_completeness_errors([enrich_case_metadata(_case(), env_type="programmatic")]) == []


def test_enrichment_rejects_unknown_environment_type():
    with pytest.raises(ValueError):
        enrich_case_metadata(_case(), env_type="production")


def test_build_suite_transform_is_opt_in_and_audited(tmp_path):
    from src.engine.dataset import audit_cases, build_suite, load_cases

    source = tmp_path / "source.jsonl"
    output = tmp_path / "core.jsonl"
    case = _case()
    source.write_text(json.dumps(case.model_dump(), ensure_ascii=False) + "\n", encoding="utf-8")

    plain = build_suite([str(source)], str(output))
    assert plain["audit"]["by_env_type"] == {"unclassified": 1}
    assert plain["audit"]["by_difficulty"] == {"unclassified": 1}

    enriched = build_suite(
        [str(source)], str(output),
        case_transform=lambda item: enrich_case_metadata(item, env_type="programmatic"),
    )
    assert enriched["audit"]["by_env_type"] == {"programmatic": 1}
    assert enriched["audit"]["by_difficulty"] == {"easy": 1}
    loaded, _ = load_cases(output)
    assert metadata_completeness_errors(loaded) == []
    assert audit_cases(loaded)["by_env_type"] == {"programmatic": 1}


def test_build_suite_cli_combines_smoke_inputs_and_dedupes(tmp_path, monkeypatch):
    import scripts.build_suite as build_script
    from src.engine.dataset import load_cases

    curated = tmp_path / "curated.jsonl"
    expansion = tmp_path / "expansion.jsonl"
    output = tmp_path / "core.jsonl"
    smoke = tmp_path / "smoke.jsonl"
    manifest = tmp_path / "manifest.json"
    legacy = _case(id="legacy", tags=["feature:state"], requires_human_confirm=True)
    _write_cases(curated, [legacy])
    _write_cases(expansion, [
        _case(id="new-a", input="计算第一个数据集的总和", tags=["capability:data-analysis"]),
        _case(id="new-b", input="计算第二个数据集的总和", tags=["capability:data-analysis"]),
        legacy,
    ])
    monkeypatch.setattr("sys.argv", [
        "build_suite.py", "--inputs", str(curated), str(expansion),
        "--output", str(output), "--smoke", str(smoke),
        "--smoke-inputs", str(curated), str(expansion), "--max-smoke", "2",
        "--manifest", str(manifest), "--enrich-t43",
    ])

    assert build_script.main() == 0
    smoke_cases, _ = load_cases(smoke, dedupe=False)
    assert len(smoke_cases) == 2
    assert {case.id for case in smoke_cases} == {"legacy", "new-a"}
    assert sum("capability:data-analysis" in case.tags for case in smoke_cases) == 1
    assert all(case.env_type == "programmatic" for case in smoke_cases)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["smoke"]["inputs"] == [str(curated), str(expansion)]
    assert payload["core"]["written"] == 3


@pytest.mark.parametrize("problem", ["missing", "conflict", "malformed"])
def test_build_suite_cli_rejects_bad_smoke_inputs_before_writing_core(tmp_path, monkeypatch, problem):
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    other = tmp_path / "other.jsonl"
    output = tmp_path / "core.jsonl"
    _write_cases(source, [_case(id="legacy")])
    if problem == "missing":
        other = tmp_path / "missing.jsonl"
    elif problem == "conflict":
        _write_cases(other, [_case(id="legacy", input="另一套冲突题面")])
    else:
        other.write_text("{bad json\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", [
        "build_suite.py", "--inputs", str(source), "--output", str(output),
        "--smoke", str(tmp_path / "smoke.jsonl"),
        "--smoke-inputs", str(source), str(other), "--manifest", str(tmp_path / "manifest.json"),
    ])

    assert build_script.main() == 1
    assert not output.exists()


def test_build_suite_cli_smoke_source_flags_are_mutually_exclusive(tmp_path, monkeypatch):
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    _write_cases(source, [_case()])
    monkeypatch.setattr("sys.argv", [
        "build_suite.py", "--inputs", str(source), "--output", str(tmp_path / "core.jsonl"),
        "--smoke-source", str(source), "--smoke-inputs", str(source),
    ])
    with pytest.raises(SystemExit) as exc:
        build_script.main()
    assert exc.value.code == 2


def test_build_suite_cli_writes_t43_and_oracle_audit(tmp_path, monkeypatch):
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    output = tmp_path / "core.jsonl"
    smoke = tmp_path / "smoke.jsonl"
    manifest = tmp_path / "manifest.json"
    source.write_text(json.dumps(_case().model_dump(), ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(output),
            "--smoke", str(smoke), "--smoke-source", str(source), "--manifest", str(manifest),
            "--enrich-t43", "--oracle-audit",
        ],
    )
    assert build_script.main() == 0
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["t43"]["env_type_distribution"] == {"programmatic": 1}
    assert payload["oracle_audit"]["total_cases"] == 1
    assert "oracle_kill_rate" in payload["oracle_audit"]
