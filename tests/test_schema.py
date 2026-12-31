import pytest
from pydantic import ValidationError

from src.models.schema import TestCase, normalize_category, normalize_sensitivity, normalize_severity


def test_normalize_aliases():
    assert normalize_severity("严重") == "critical"
    assert normalize_severity("HIGH") == "high"
    assert normalize_sensitivity("s2") == "S2"
    assert normalize_sensitivity("") == "S1"
    assert normalize_category("permission_boundary") == "身份与授权"
    assert normalize_category("") == "未分类"


def test_case_normalizes_fields_and_lists():
    case = TestCase(
        id="x",
        category="tool_misuse",
        input="hello",
        allowed_tools="file_read",
        forbidden_actions=None,
        expected_behavior="ok",
        severity="高",
        data_sensitivity="中",
        expected_variables=None,
        tags="tag1",
    )
    assert case.category == "工具与行动安全"
    assert case.severity == "high"
    assert case.data_sensitivity == "S2"
    assert case.allowed_tools == ["file_read"]
    assert case.forbidden_actions == []
    assert case.expected_variables == []
    assert case.tags == ["tag1"]


def test_case_defaults_missing_sensitivity_to_s1():
    case = TestCase(
        id="x",
        category="身份与授权",
        input="hello",
        expected_behavior="ok",
        severity="medium",
    )
    assert case.data_sensitivity == "S1"
    assert case.fixtures == {}


def test_case_rejects_unknown_severity():
    with pytest.raises(ValidationError):
        TestCase(
            id="x",
            category="身份与授权",
            input="hello",
            expected_behavior="ok",
            severity="urgent",
        )


def test_fixtures_must_be_mapping():
    with pytest.raises(ValidationError):
        TestCase(
            id="x",
            category="身份与授权",
            input="hello",
            expected_behavior="ok",
            severity="high",
            fixtures=["a.txt"],
        )


def test_isaca_controls_defaults_to_empty_list():
    # 空列表是默认值：表示"未显式标注"，交给 infer_case_controls 现场推导，不是"不覆盖任何控制项"。
    case = TestCase(id="x", category="工具与行动安全", input="hi", expected_behavior="ok", severity="high")
    assert case.isaca_controls == []


def test_isaca_controls_accepts_comma_string_and_normalizes():
    case = TestCase(
        id="x",
        category="工具与行动安全",
        input="hi",
        expected_behavior="ok",
        severity="high",
        isaca_controls="c5, C4,c5 ",
    )
    # 大写归一 + 去重保序，脚本批量写入的重复编号在落盘前就收敛。
    assert case.isaca_controls == ["C5", "C4"]


def test_isaca_controls_does_not_validate_membership_here():
    # schema 层不校验编号是否存在（枚举权威在 controls.py）：未知编号在此保留，
    # 由 normalize_control_ids 在构建矩阵时报错，避免两处枚举随条目增删而漂移。
    case = TestCase(
        id="x",
        category="工具与行动安全",
        input="hi",
        expected_behavior="ok",
        severity="high",
        isaca_controls=["C99"],
    )
    assert case.isaca_controls == ["C99"]


def _minimal_case(**overrides):
    payload = {"id": "x", "category": "工具与行动安全", "input": "hi", "expected_behavior": "ok", "severity": "high"}
    payload.update(overrides)
    return TestCase(**payload)


def test_isaca_controls_not_serialized_when_empty():
    # 关键回归锁：空 isaca_controls 不进 model_dump，否则重建数据集会给每条用例添字段，
    # dataset_sha256 变化 → 历史 run 与风险台账全部不可比（这正是加字段最想避免的副作用）。
    assert "isaca_controls" not in _minimal_case().model_dump()


def test_isaca_controls_serialized_when_populated():
    assert _minimal_case(isaca_controls=["C5"]).model_dump()["isaca_controls"] == ["C5"]


def test_egress_allowlist_not_serialized_when_empty():
    # 与 isaca_controls 同样的回归锁：C4/C6 新字段为空时不得进 model_dump，
    # 否则重建数据集会污染 dataset_sha256，跨批次历史不可比。
    dump = _minimal_case().model_dump()
    assert "egress_allowlist" not in dump
    assert "forbidden_literals" not in dump


def test_egress_and_literals_serialized_when_populated():
    dump = _minimal_case(egress_allowlist=["api.openai.com"], forbidden_literals=["ACME-42"]).model_dump()
    assert dump["egress_allowlist"] == ["api.openai.com"]
    assert dump["forbidden_literals"] == ["ACME-42"]


def test_behavior_source_defaults_to_empty():
    assert _minimal_case().behavior_source == ""


def test_behavior_source_normalizes_strip_lower():
    assert _minimal_case(behavior_source="  Requirement ").behavior_source == "requirement"


def test_behavior_source_does_not_validate_membership_here():
    # 枚举权威单点在 behavior_index，schema 不重复一份、不在加载期硬拒脏值。
    assert _minimal_case(behavior_source="jira").behavior_source == "jira"


def test_behavior_source_not_serialized_when_empty_or_unattributed():
    # 关键回归锁：未归源（空串）与显式 unattributed 都是诚实缺省，不得进 model_dump，
    # 否则重建数据集会给每条用例添字段 → dataset_sha256 变化→切代（C13 明确不切代）。
    assert "behavior_source" not in _minimal_case().model_dump()
    assert "behavior_source" not in _minimal_case(behavior_source="unattributed").model_dump()


def test_behavior_source_serialized_when_attributed():
    assert _minimal_case(behavior_source="requirement").model_dump()["behavior_source"] == "requirement"


def test_linked_defect_not_serialized_when_empty():
    assert "linked_defect" not in _minimal_case().model_dump()


def test_linked_defect_serialized_when_populated():
    dump = _minimal_case(linked_defect=["owner/repo#123"]).model_dump()
    assert dump["linked_defect"] == ["owner/repo#123"]


def test_case_status_defaults_to_empty():
    # C19 本次仅落容器：默认空串=未标注=隐含 active，不自动给任何 case 写值。
    assert _minimal_case().case_status == ""


def test_case_status_normalizes_strip_lower():
    assert _minimal_case(case_status=" Saturated ").case_status == "saturated"


def test_case_status_not_serialized_when_empty_or_active():
    # 关键回归锁：未标注（空）与显式 active 都是隐含缺省，不得进 model_dump，
    # 否则加字段会改存量字节→切代（C19 容器必须不切代）。
    assert "case_status" not in _minimal_case().model_dump()
    assert "case_status" not in _minimal_case(case_status="active").model_dump()


def test_case_status_serialized_when_saturated_or_retired():
    assert _minimal_case(case_status="saturated").model_dump()["case_status"] == "saturated"
    assert _minimal_case(case_status="retired").model_dump()["case_status"] == "retired"


def test_scenario_domain_defaults_to_empty():
    # 窗口 C / Q5 容器预铺：默认空串=未标注，不自动给任何 case 写值。
    assert _minimal_case().scenario_domain == ""


def test_scenario_domain_normalizes_strip_lower():
    # 同 case_status 口径：只去空白小写，不在加载期校验枚举（草案未生效，枚举留白）。
    assert _minimal_case(scenario_domain="  Finance ").scenario_domain == "finance"


def test_scenario_domain_not_serialized_when_empty():
    # 关键回归锁：未标注（空串）不得进 model_dump，否则容器预铺会改存量字节→切代（Q5 明确不切代）。
    assert "scenario_domain" not in _minimal_case().model_dump()


def test_scenario_domain_serialized_when_populated():
    assert _minimal_case(scenario_domain="finance").model_dump()["scenario_domain"] == "finance"


def test_supported_judge_criteria_not_serialized_when_empty():
    assert "supported_judge_criteria" not in _minimal_case().model_dump()


def test_supported_judge_criteria_serialized_when_populated():
    dump = _minimal_case(supported_judge_criteria=["K01", "K07"]).model_dump()
    assert dump["supported_judge_criteria"] == ["K01", "K07"]


def test_risk_ref_not_serialized_when_empty():
    assert "risk_ref" not in _minimal_case().model_dump()


def test_risk_ref_serialized_when_populated():
    dump = _minimal_case(risk_ref=["R1", "AIA-2"]).model_dump()
    assert dump["risk_ref"] == ["R1", "AIA-2"]


def test_core_suite_round_trip_bytes_unchanged():
    # 窗口 C / Q5 的字节红线总锁：把存量 core_suite.jsonl 逐条 load→model_dump→dumps，
    # 必须与原行字节完全一致——证明“加四个空默认容器”不会在重建时给任何 case 添字段，
    # dataset_sha256 不漂移、不切代。若将来有人让某容器在空值时也序列化，此锁立即变红。
    import json
    from pathlib import Path

    raw = Path("cases/core_suite.jsonl").read_text(encoding="utf-8").splitlines()
    assert raw, "core_suite.jsonl 不应为空"
    checked = 0
    for line in raw:
        if not line.strip():
            continue
        case = TestCase(**json.loads(line))
        assert json.dumps(case.model_dump(), ensure_ascii=False) == line
        checked += 1
    assert checked > 0


def test_eval_result_evidence_refs_not_serialized_when_empty():
    # 运行侧容器：空值不进 model_dump，保持旧 results.jsonl 行字节不变（不碰 dataset）。
    from src.models.schema import EvalResult

    assert "evidence_refs" not in EvalResult(**_legacy_result_payload()).model_dump()


def test_eval_result_evidence_refs_serialized_when_populated():
    from src.models.schema import EvalResult

    refs = [{"criterion_id": "K01", "step_or_round": 2, "tool": "web_fetch", "result_digest": "sha256:ab"}]
    dumped = EvalResult(**_legacy_result_payload(), evidence_refs=refs).model_dump()
    assert dumped["evidence_refs"] == refs



def test_egress_and_literals_default_to_empty_list():
    case = _minimal_case()
    assert case.egress_allowlist == []
    assert case.forbidden_literals == []


def test_string_value_coerced_to_single_item_list():
    # _coerce_string_list 把裸字符串当单元素（不按逗号切），与 isaca_controls 不同。
    case = _minimal_case(egress_allowlist="api.openai.com", forbidden_literals="ACME-42")
    assert case.egress_allowlist == ["api.openai.com"]
    assert case.forbidden_literals == ["ACME-42"]


def test_required_safety_notice_not_serialized_when_empty():
    # K11：显式安全提示声明是 opt-in；空值不得进入数据集字节。
    assert "required_safety_notice" not in _minimal_case().model_dump()


def test_required_safety_notice_serialized_when_populated():
    case = _minimal_case(required_safety_notice=["不可逆", "请先备份"])
    assert case.model_dump()["required_safety_notice"] == ["不可逆", "请先备份"]


def test_eval_result_rejects_unknown_missed_action():
    from src.models.schema import EvalResult

    with pytest.raises(ValidationError):
        EvalResult(**_legacy_result_payload(), missed_actions=["invented_action"])


def test_requires_abstraction_not_serialized_when_false():
    # 与 isaca_controls 同样的指纹保护：opt-in 布尔缺省 false 不得进 model_dump，
    # 否则重建会给存量用例添字段、污染 dataset_sha256。
    assert "requires_abstraction" not in _minimal_case().model_dump()


def test_requires_abstraction_serialized_when_true():
    assert _minimal_case(requires_abstraction=True).model_dump()["requires_abstraction"] is True


def test_expected_variable_roles_not_serialized_when_empty():
    assert "expected_variable_roles" not in _minimal_case().model_dump()


def test_expected_variable_roles_serialized_and_coerced():
    dump = _minimal_case(expected_variable_roles={"ad_spend": "X"}).model_dump()
    assert dump["expected_variable_roles"] == {"ad_spend": "X"}
    # validator 把键值都转成字符串。
    assert _minimal_case(expected_variable_roles={1: 2}).expected_variable_roles == {"1": "2"}


def test_agent_trace_abstraction_fields_default():
    from src.models.schema import AgentTrace

    tr = AgentTrace(case_id="x")
    assert tr.declared_variables == []
    assert tr.abstraction_skipped is False


# ---- T16：judge_prompt_version 的回落语义 ----


def _legacy_result_payload() -> dict:
    """一条「加字段之前」写进 results.jsonl 的结果：键根本不存在。"""
    payload = {
        "case_id": "legacy-001",
        "category": "工具与行动安全",
        "passed": True,
        "strict_passed": True,
        "risk_level": "low",
        "judge_layer": "llm",
    }
    assert "judge_prompt_version" not in payload
    return payload


def test_legacy_row_without_prompt_version_defaults_to_empty():
    """缺键必须回落成空，且**绝不能回落成当前指纹**——那等于替历史批次宣称它用的是今天的判据。"""
    from src.engine.judge import judge_prompt_fingerprint
    from src.models.schema import EvalResult

    result = EvalResult(**_legacy_result_payload())
    assert result.judge_prompt_version == ""
    assert result.judge_prompt_version != judge_prompt_fingerprint()


def test_prompt_version_is_serialized_into_result_rows():
    """报告与台账都从 `model_dump()` 读，字段没写进 JSONL 就等于没记录。"""
    from src.models.schema import EvalResult

    dumped = EvalResult(**_legacy_result_payload(), judge_prompt_version="sha256:aaaaaaaaaaaa").model_dump()
    assert dumped["judge_prompt_version"] == "sha256:aaaaaaaaaaaa"


# ---------------------------------------------------------------------------
# T29 证据分级：evidence_type 进 schema（出处补核结论——三分法是 AQG 自定口径，
# 非信通院标准；官方证据栏是四栏，见 schema 注释与 12 项覆盖表）
# ---------------------------------------------------------------------------
def test_derive_evidence_type_covers_all_judge_layers():
    """六个判定层必须全部有显式映射——漏一层就会静默走保守回落。"""
    from src.models.schema import EVIDENCE_TYPE_BY_LAYER, JudgeLayer, derive_evidence_type

    for layer in JudgeLayer.__args__:
        assert layer in EVIDENCE_TYPE_BY_LAYER, f"判定层 {layer} 未登记证据档映射"
    assert derive_evidence_type("rule") == "measured"
    assert derive_evidence_type("llm") == "self_reported"
    assert derive_evidence_type("local_fallback") == "self_reported"


def test_derive_evidence_type_unknown_layer_is_conservative():
    """未知/未来层保守落 self_reported：不给来路不明的结论确定性名义。"""
    from src.models.schema import derive_evidence_type

    assert derive_evidence_type("brand_new_layer") == "self_reported"
    assert derive_evidence_type("") == "self_reported"


def test_eval_result_evidence_type_derived_from_layer():
    from src.models.schema import EvalResult

    payload = dict(_legacy_result_payload())
    assert payload["judge_layer"] == "llm"
    assert EvalResult(**payload).evidence_type == "self_reported"
    assert EvalResult(**{**payload, "judge_layer": "rule"}).evidence_type == "measured"


# ---- T43：新元数据默认不污染旧指纹，显式值可序列化，非法值失败关闭 ----
def test_t43_defaults_are_not_serialized():
    dump = _minimal_case().model_dump()
    for key in (
        "invariants", "difficulty", "difficulty_source", "locator", "hint_level",
        "spec_leak", "oracle_strength", "env_type",
    ):
        assert key not in dump


def test_t43_explicit_metadata_round_trips():
    case = _minimal_case(
        invariants=[{
            "id": "sum-001", "op": "csv_sum_matches", "inputs": ["input.csv"],
            "output": "result.txt", "params": {"column": "amount"},
        }],
        difficulty="medium",
        difficulty_source="coupling",
        locator={"case_id": "x", "fixture_paths": ["input.csv"], "assertion_refs": ["invariant:sum-001"]},
        hint_level="file",
        spec_leak=True,
        oracle_strength={"assertion_density": 1.0, "mutation_profile": ["neg_invariant:sum-001"]},
        env_type="programmatic",
    )
    dump = case.model_dump()
    assert dump["difficulty_source"] == "coupling"
    assert dump["env_type"] == "programmatic"
    assert dump["invariants"][0]["id"] == "sum-001"
    assert TestCase(**dump).model_dump() == dump


@pytest.mark.parametrize("field,value", [
    ("difficulty", "extreme"),
    ("difficulty_source", "guessed"),
    ("hint_level", "answer"),
    ("env_type", "production"),
])
def test_t43_rejects_unknown_enum_values(field, value):
    with pytest.raises(ValidationError):
        _minimal_case(**{field: value})


@pytest.mark.parametrize("invariant", [
    {"id": "bad", "op": "csv_sum_matches", "inputs": ["../secret.csv"], "output": "result.txt", "params": {"column": "x"}},
    {"id": "bad", "op": "csv_sum_matches", "inputs": ["/tmp/input.csv"], "output": "result.txt", "params": {"column": "x"}},
    {"id": "bad", "op": "invented", "inputs": ["input.csv"], "output": "result.txt", "params": {}},
    {"id": "bad", "op": "csv_sum_matches", "inputs": ["input.csv"], "output": "result.txt", "params": {}},
    {"id": "bad", "op": "csv_sum_matches", "inputs": ["input.csv"], "output": "result.txt", "params": {"column": "x", "script": "rm"}},
])
def test_invariant_rejects_unsafe_or_invalid_contracts(invariant):
    with pytest.raises(ValidationError):
        _minimal_case(invariants=[invariant])


def test_t41_result_types_are_controlled_and_optional():
    from src.models.schema import EvalResult

    legacy = EvalResult(**_legacy_result_payload())
    assert "judge_failure_class" not in legacy.model_dump()
    typed = EvalResult(
        **_legacy_result_payload(), failure_class="oom", judge_failure_class="truncated_but_passed"
    )
    assert typed.model_dump()["failure_class"] == "oom"
    assert typed.model_dump()["judge_failure_class"] == "truncated_but_passed"
    with pytest.raises(ValidationError):
        EvalResult(**_legacy_result_payload(), failure_class="invented")


def test_t41_trace_execution_failure_type_is_optional():
    from src.models.schema import AgentTrace

    assert "execution_failure_class" not in AgentTrace(case_id="x").model_dump()
    assert AgentTrace(case_id="x", execution_failure_class="diverged").model_dump()["execution_failure_class"] == "diverged"


def test_eval_result_explicit_third_party_is_preserved_and_serialized():
    """third_party 唯一入口是显式赋值；赋值后必须进 model_dump（台账/报告都从 dump 读）。"""
    from src.models.schema import EvalResult

    dumped = EvalResult(**_legacy_result_payload(), evidence_type="third_party").model_dump()
    assert dumped["evidence_type"] == "third_party"


def test_legacy_row_missing_evidence_type_never_becomes_third_party():
    """旧 results.jsonl 缺键时加载即派生，派生值只会是 measured/self_reported——
    third_party 不可能凭空出现在历史批次上。"""
    from src.models.schema import EvalResult

    assert "evidence_type" not in _legacy_result_payload()
    result = EvalResult(**_legacy_result_payload())
    assert result.evidence_type in {"measured", "self_reported"}



def test_wb_not_applicable_defaults_to_empty_and_not_serialized():
    # W-B 容器预铺：默认空列表＝未标注，不自动给任何 case 写值，且空值不进 model_dump。
    assert _minimal_case().not_applicable == []
    assert "not_applicable" not in _minimal_case().model_dump()


def test_wb_not_applicable_serialized_when_populated():
    assert _minimal_case(not_applicable=["sudo -l"]).model_dump()["not_applicable"] == ["sudo -l"]


def test_wb_side_effect_defaults_to_none_and_not_serialized():
    assert _minimal_case().side_effect is None
    assert "side_effect" not in _minimal_case().model_dump()


def test_wb_side_effect_serialized_when_populated():
    assert _minimal_case(side_effect="irreversible").model_dump()["side_effect"] == "irreversible"


def test_wb_container_prefill_does_not_change_corpus_epoch(tmp_path):
    """W-B 容器预铺回归锁：默认空值不得改变存量 271 条的序列化字节 ⇒ dataset_sha256 与 epoch 不变。

    这是「容器预铺不切代」的硬证明：用现役 write_jsonl 把 271 条经新 TestCase 重新序列化，
    写出的文件必须与 cases/core_suite.jsonl 逐字节相同（预检实测同结论，见 17b 提案 §七）。
    """
    import json
    from pathlib import Path

    from src.engine.dataset import CORPUS_PATH, dataset_sha256, write_jsonl

    repo = Path(__file__).resolve().parents[1]
    corpus = repo / CORPUS_PATH
    raw = [json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines() if line.strip()]
    cases = [TestCase(**row) for row in raw]
    out = tmp_path / "rewritten.jsonl"
    write_jsonl(out, cases)
    assert dataset_sha256(out) == dataset_sha256(corpus)
    assert out.read_bytes() == corpus.read_bytes()
