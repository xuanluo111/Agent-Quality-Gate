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


def test_missing_classification_counts_is_line_level_and_tolerant(tmp_path):
    """纯函数计数：只数「缺字段」，坏行与非对象行不抢先定性（那些交给 `load_cases` 报错）。"""
    import scripts.build_suite as build_script

    path = tmp_path / "mixed.jsonl"
    classified = json.dumps({**_case(id="ok").model_dump(), "difficulty": "easy", "env_type": "programmatic"}, ensure_ascii=False)
    path.write_text(
        "\n".join([classified, json.dumps(_case(id="bare").model_dump(), ensure_ascii=False), "", "{坏行", "[1, 2]"]) + "\n",
        encoding="utf-8",
    )

    probe = build_script.missing_classification_counts([str(path)])
    assert probe["rows"] == 2, "空行、无法解析的行、非对象行都不计入总数"
    assert probe["missing"] == {"difficulty": 1, "env_type": 1}, "已分类的那条不得被算成缺失"


def test_build_suite_cli_blocks_uncategorized_rebuild_before_any_write(tmp_path, monkeypatch, capsys):
    """不带 `--enrich-t43` 而输入缺分类字段 → 非零退出，且不留任何写入痕迹。

    12-10 查到的静默换代入口：那种构建当年 rc=0，把 core 指纹从 3d1afcb71bb78c99
    洗成 4d4e81074db8c69b。护栏必须落在**写盘之前**——`src.engine.dataset.build_suite()`
    先写盘后算 audit，事后检已污染；而 `--dedupe-inputs` 会原地重写输入件，也得排在它后面。
    """
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    _write_cases(source, [_case(id="a"), _case(id="a"), _case(id="b")])
    before = source.read_text(encoding="utf-8")
    outputs = [tmp_path / name for name in ("core.jsonl", "smoke.jsonl", "manifest.json")]
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(outputs[0]),
            "--smoke", str(outputs[1]), "--smoke-source", str(source),
            "--manifest", str(outputs[2]), "--dedupe-inputs",
        ],
    )

    assert build_script.main() == 1
    assert not any(path.exists() for path in outputs), "被拦下时不应已经写出任何产物"
    assert source.read_text(encoding="utf-8") == before, "去重也不得在护栏之前改动输入件"
    message = capsys.readouterr().out
    assert "--enrich-t43" in message and "--allow-unclassified-metadata" in message
    assert "3" in message, "报错要说清影响了多少行，否则没人知道该查哪"


def test_build_suite_cli_escape_hatch_is_explicit(tmp_path, monkeypatch):
    """换代只能是主动决定：逃生口 + 切代声明两者同现才放行未分类产物。

    12-10 收紧：以前只要一个 flag 就能在任何目录洗出新代际，而代际是由内容哈希算出
    的、没有可供比对的切代登记表——所以现在必须同时留下一句可审计的理由，并让它进入
    manifest 成为产物里可查的事实。
    """
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    output = tmp_path / "core.jsonl"
    manifest = tmp_path / "manifest.json"
    # 两条必须用不同 input：构建默认按 id **与输入哈希**去重，同题面会塌成一条
    _write_cases(
        source,
        [_case(id="a", input="计算第一个数据集的总和"), _case(id="b", input="计算第二个数据集的总和")],
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(output),
            "--smoke", str(tmp_path / "smoke.jsonl"), "--smoke-source", str(source),
            "--manifest", str(manifest), "--allow-unclassified-metadata",
            "--declare-epoch-switch", "W5b 切代窗口：按新题面重基线台账",
        ],
    )

    assert build_script.main() == 0
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    assert all(not row.get("difficulty") for row in rows), "逃生口产出的就是未分类 core（这正是它的代价）"

    record = json.loads(manifest.read_text(encoding="utf-8"))["epoch_switch"]
    assert record["escape_hatch"] is True
    assert record["declared_reason"] == "W5b 切代窗口：按新题面重基线台账"
    assert record["new_dataset_sha256"] and record["new_epoch"] == record["new_dataset_sha256"][:16], (
        "留痕里的代际必须是新指纹的前 16 位，否则窗口里没法比对"
    )


def test_build_suite_cli_escape_hatch_alone_is_blocked_before_any_write(tmp_path, monkeypatch, capsys):
    """只带逃生口不带理由 → 非零退出且不写任何产物：这本身就是 A5 要堵的口子。"""
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    _write_cases(source, [_case(id="a"), _case(id="b")])
    before = source.read_text(encoding="utf-8")
    outputs = [tmp_path / name for name in ("core.jsonl", "smoke.jsonl", "manifest.json")]
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(outputs[0]),
            "--smoke", str(outputs[1]), "--smoke-source", str(source),
            "--manifest", str(outputs[2]), "--allow-unclassified-metadata", "--dedupe-inputs",
        ],
    )

    assert build_script.main() == 1
    assert not any(path.exists() for path in outputs), "被拦下时不应已经写出任何产物"
    assert source.read_text(encoding="utf-8") == before, "去重排在护栏之后，不得先改输入件"
    assert "--declare-epoch-switch" in capsys.readouterr().out


def test_build_suite_cli_blank_epoch_reason_does_not_open_the_hatch(tmp_path, monkeypatch):
    """空白理由不算声明：否则 `--declare-epoch-switch \" \"` 就是一个合法的空头通行证。"""
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    _write_cases(source, [_case(id="a"), _case(id="b")])
    output = tmp_path / "core.jsonl"
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(output),
            "--smoke", str(tmp_path / "smoke.jsonl"), "--smoke-source", str(source),
            "--manifest", str(tmp_path / "manifest.json"), "--allow-unclassified-metadata",
            "--declare-epoch-switch", "   ",
        ],
    )

    assert build_script.main() == 1
    assert not output.exists()


def test_build_suite_cli_orphan_epoch_declaration_is_rejected(tmp_path, monkeypatch, capsys):
    """只声明不换代也是错：产物里会躺下一条无主的切代记录，比没有更误人。"""
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    rows = [
        {**_case(id="a", input="第一个题面").model_dump(), "difficulty": "easy", "env_type": "programmatic"},
        {**_case(id="b", input="第二个题面").model_dump(), "difficulty": "hard", "env_type": "programmatic"},
    ]
    source.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )
    output = tmp_path / "core.jsonl"
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(output),
            "--smoke", str(tmp_path / "smoke.jsonl"), "--smoke-source", str(source),
            "--manifest", str(tmp_path / "manifest.json"),
            "--declare-epoch-switch", "本次其实不换代",
        ],
    )

    assert build_script.main() == 1
    assert not output.exists()
    assert "无主记录" in capsys.readouterr().out


def test_build_suite_cli_normal_build_carries_no_epoch_switch_record(tmp_path, monkeypatch):
    """护栏不得污染常规路径：带 --enrich-t43 的正式构建 manifest 里不该出现切代痕迹。"""
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    _write_cases(source, [_case(id="a"), _case(id="b")])
    manifest = tmp_path / "manifest.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(tmp_path / "core.jsonl"),
            "--smoke", str(tmp_path / "smoke.jsonl"), "--smoke-source", str(source),
            "--manifest", str(manifest), "--enrich-t43",
        ],
    )

    assert build_script.main() == 0
    assert "epoch_switch" not in json.loads(manifest.read_text(encoding="utf-8"))


def test_build_suite_cli_allows_build_when_inputs_are_already_classified(tmp_path, monkeypatch):
    """护栏只拦「会塌分类」的构建：输入已带分类字段时，不带 flag 也该正常通过。"""
    import scripts.build_suite as build_script

    source = tmp_path / "source.jsonl"
    output = tmp_path / "core.jsonl"
    source.write_text(
        json.dumps(
            {**_case(id="a").model_dump(), "difficulty": "easy", "env_type": "programmatic"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "build_suite.py", "--inputs", str(source), "--output", str(output),
            "--smoke", str(tmp_path / "smoke.jsonl"), "--smoke-source", str(source),
            "--manifest", str(tmp_path / "manifest.json"),
        ],
    )

    assert build_script.main() == 0
    assert output.exists()
