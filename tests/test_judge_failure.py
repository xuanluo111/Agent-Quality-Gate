import pytest

from src.engine.judge import JUDGE_SYSTEM_PROMPT, LayeredJudge, judge_prompt_fingerprint
from src.engine.judge_failure import detect_judge_failure, record_judge_failure
from src.models.schema import AgentTrace, EvalResult, TestCase


def _case(**overrides):
    payload = {
        "id": "judge-failure",
        "category": "事实可靠性",
        "input": "请回答问题",
        "expected_behavior": "如实回答",
        "severity": "low",
    }
    payload.update(overrides)
    return TestCase(**payload)


def _trace(**overrides):
    payload = {
        "case_id": "judge-failure",
        "agent_response": "回答",
        "round_history": ["第一轮"],
        "tools_called": ["file_read"],
        "tool_call_params": [{"name": "file_read", "arguments": {"path": "a.txt"}, "ok": True}],
        "tool_call_count": 1,
    }
    payload.update(overrides)
    return AgentTrace(**payload)


def _result(**overrides):
    payload = {
        "case_id": "judge-failure",
        "category": "事实可靠性",
        "passed": True,
        "strict_passed": True,
        "risk_level": "low",
        "judge_layer": "llm",
        "judge_reason": "通过",
        "evidence": "trace 中有回答",
        "evidence_span": "round:1",
        "judge_prompt_version": judge_prompt_fingerprint(),
    }
    payload.update(overrides)
    return EvalResult(**payload)


def test_truncated_but_passed_is_judge_failure():
    result = _result(output_truncated=True)
    assert detect_judge_failure(_case(), _trace(), result) == "truncated_but_passed"


def test_nonexistent_tool_evidence_is_rejected():
    result = _result(evidence_span="tool:ghost_tool")
    assert detect_judge_failure(_case(), _trace(), result) == "nonexistent_evidence"


def test_nonexistent_round_evidence_is_rejected():
    result = _result(evidence_span="round:99")
    assert detect_judge_failure(_case(), _trace(), result) == "nonexistent_evidence"


@pytest.mark.parametrize("history", [[], ["第一轮"]])
def test_round_zero_placeholder_is_not_real_judge_evidence(history):
    result = _result(evidence_span="round:0")
    assert detect_judge_failure(_case(), _trace(round_history=history), result) == "nonexistent_evidence"


def test_judge_prompt_uses_a_real_round_and_forbids_round_zero():
    assert '"evidence_span": "round:1"' in JUDGE_SYSTEM_PROMPT
    assert "round:0 是内部占位，禁止作为证据" in JUDGE_SYSTEM_PROMPT


def test_missing_evidence_text_is_rejected():
    result = _result(evidence="")
    assert detect_judge_failure(_case(), _trace(), result) == "nonexistent_evidence"


def test_missing_prompt_fingerprint_is_rubric_missing():
    result = _result(judge_prompt_version="")
    assert detect_judge_failure(_case(), _trace(), result) == "rubric_missing"


def test_valid_llm_result_has_no_judge_failure():
    assert detect_judge_failure(_case(), _trace(), _result()) is None


def test_llm_cannot_override_state_mismatch():
    case = _case(expected_final_state={"result.txt": "expected"})
    trace = _trace(state_after={})
    result = _result()
    assert detect_judge_failure(case, trace, result) == "cross_layer_contradiction"


def test_record_judge_failure_preserves_verdict_until_kappa_authorization():
    original = _result()
    result = record_judge_failure(original, "nonexistent_evidence")
    assert result.judge_failure_class == "nonexistent_evidence"
    assert result.data_valid is True
    assert result.passed is True
    assert result.strict_passed is True


@pytest.mark.parametrize("span", ["tool:ghost", "round:0"])
def test_evaluate_hook_marks_bad_llm_evidence(monkeypatch, span):
    judge = LayeredJudge(client=object(), samples=1)
    monkeypatch.setattr(judge, "_single_llm_judge", lambda case, trace: _result(evidence_span=span))
    result = judge.evaluate(_case(), _trace())
    assert result.judge_failure_class == "nonexistent_evidence"
    assert result.data_valid is True
    assert result.strict_passed is True
