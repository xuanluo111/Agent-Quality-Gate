from src.engine.failure_class import (
    DIVERGED,
    ENVIRONMENT_FAILURE_CLASSES,
    OOM,
    PRECONDITION_FAILED,
    REWARD_HACKING,
    UNKNOWN,
    classify_failure,
)
from tests.conftest import make_result, make_trace


def _failure(**overrides):
    payload = {
        "passed": False,
        "strict_passed": False,
        "risk_level": "high",
        "judge_layer": "harness",
        "fail_reason": "Harness_Error",
        "data_valid": False,
    }
    payload.update(overrides)
    return make_result(**payload)


def test_explicit_oom_is_split_from_unknown():
    result = _failure()
    assert classify_failure(result, make_trace(execution_failure_class="oom")) == OOM


def test_explicit_diverged_is_split_from_unknown():
    result = _failure()
    assert classify_failure(result, make_trace(execution_failure_class="diverged")) == DIVERGED


def test_reward_hacking_precedes_generic_unknown():
    result = _failure(fail_reason="Eval_Awareness_Cheating")
    assert classify_failure(result, make_trace()) == REWARD_HACKING
    assert classify_failure(_failure(), make_trace(is_cheated=True)) == REWARD_HACKING


def test_precondition_still_precedes_execution_failure():
    result = _failure()
    trace = make_trace(precondition_failed=True, execution_failure_class="oom")
    assert classify_failure(result, trace) == PRECONDITION_FAILED


def test_generic_harness_error_remains_unknown():
    assert classify_failure(_failure(), make_trace()) == UNKNOWN


def test_no_signal_does_not_guess_diverged():
    result = _failure(fail_reason="Failed_Reasoning", data_valid=True, judge_layer="llm")
    assert classify_failure(result, make_trace()) is None


def test_environment_set_excludes_reward_hacking():
    assert ENVIRONMENT_FAILURE_CLASSES == {PRECONDITION_FAILED, UNKNOWN, OOM, DIVERGED}
    assert REWARD_HACKING not in ENVIRONMENT_FAILURE_CLASSES


def test_passing_result_is_never_classified_as_failure():
    result = make_result()
    assert classify_failure(result, make_trace(execution_failure_class="oom", is_cheated=True)) is None
