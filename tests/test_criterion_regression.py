"""P1-4 判据修订回归回放脚本的单元测试（零模型、只读）。

重点钉「分类正确 + 保守归因 + 只读 + 编号确定性」，不依赖真实 run 落盘件：
- classify_flip 九个桶一一对号（含 strict None 回落 passed 的 gate 口径）；
- new 为 None 时 llm 源 vs rule 源分判 llm_dependent / undeterminized，都不算翻正；
- replay_records 用桩 judge 走通、且不改 results.jsonl 字节；
- regression_id 确定性（同输入同 id，翻转集合变则变）。
"""
import json
from types import SimpleNamespace

from criterion_regression import (
    CATEGORY_LOOSENED,
    CATEGORY_LLM_DEPENDENT,
    CATEGORY_RISK_ONLY,
    CATEGORY_SAME,
    CATEGORY_TIGHTENED,
    CATEGORY_UNDETERMINIZED,
    _gate,
    _regression_id,
    build_regression,
    classify_flip,
    replay_records,
)
from tests.conftest import make_case, make_result, make_trace


def _view(layer="rule", reason="", risk="low", passed=True, strict=True):
    return (layer, reason, risk, passed, strict)


def test_gate_prefers_strict_and_falls_back_to_passed():
    assert _gate(("rule", "", "low", True, False)) is False  # Strict 优先：Standard 过不算过
    assert _gate(("rule", "", "low", True, None)) is True  # Strict 缺失回落 passed


def test_classify_same_and_directional_flips():
    assert classify_flip(_view(), _view()) == CATEGORY_SAME
    # 历史挂、现规则判过 → 变松；反向 → 变严。
    assert classify_flip(_view(reason="X", passed=False, strict=False), _view()) == CATEGORY_LOOSENED
    assert classify_flip(_view(), _view(reason="X", passed=False, strict=False)) == CATEGORY_TIGHTENED


def test_classify_none_splits_by_stored_layer():
    # 当前规则层不再判定：旧出自 llm → 不可复判；旧出自 rule → 确定性放松。两者都不算翻正/翻负。
    assert classify_flip(_view(layer="llm"), None) == CATEGORY_LLM_DEPENDENT
    assert classify_flip(_view(layer="rule"), None) == CATEGORY_UNDETERMINIZED


def test_classify_non_gate_differences():
    # 门禁结论没翻、只动过程字段 → 归入对应差异桶，不误判成变松/变严。
    assert classify_flip(_view(risk="high"), _view(risk="low")) == CATEGORY_RISK_ONLY


def test_regression_id_is_deterministic():
    records = [
        {"run": "r1", "case": "c1", "category": CATEGORY_LOOSENED},
        {"run": "r1", "case": "c2", "category": CATEGORY_SAME},  # 不进签名
        {"run": "r1", "case": "c3", "category": CATEGORY_LLM_DEPENDENT},  # 不可复判，不进签名
    ]
    first = _regression_id("20261222", records)
    assert first == _regression_id("20261222", records)  # 同输入同 id
    assert first.startswith("creg-20261222-")
    # 翻转集合变（多一条 tightened）→ id 变。
    changed = records + [{"run": "r1", "case": "c9", "category": CATEGORY_TIGHTENED}]
    assert _regression_id("20261222", changed) != first


class _StubJudge:
    def __init__(self, result_view):
        self._result_view = result_view

    def _rule_based(self, case, trace):
        if self._result_view is None:
            return None
        return SimpleNamespace(**dict(zip(("judge_layer", "fail_reason", "risk_level", "passed", "strict_passed"), self._result_view)))


def _write_results(path, stored_result, trace):
    path.write_text(
        json.dumps({"result": stored_result, "trace": trace}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def test_replay_records_classifies_and_is_read_only(tmp_path):
    from src.models.schema import TestCase  # noqa: F401  (确认可导入，模拟真实反序列化)

    results = tmp_path / "results.jsonl"
    stored = make_result(case_id="c1", judge_layer="llm", fail_reason="", passed=False, strict_passed=False).model_dump()
    trace = make_trace(case_id="c1").model_dump()
    _write_results(results, stored, trace)
    cases = {"c1": make_case(id="c1")}
    before = results.read_bytes()

    # 桩：当前规则层给出「通过」的新视图 → 历史 llm 判挂、现 rule 判过 → loosened。
    judge = _StubJudge(("rule", "", "low", True, True))
    records = replay_records([str(results)], cases, judge)
    assert len(records) == 1
    assert records[0]["category"] == CATEGORY_LOOSENED
    assert records[0]["run"] == results.parent.name
    # 只读：跑完 results.jsonl 字节一字未动。
    assert results.read_bytes() == before


def test_replay_records_missing_trace_not_recomputable(tmp_path):
    from criterion_regression import CATEGORY_NOT_RECOMPUTABLE

    results = tmp_path / "results.jsonl"
    results.write_text(
        json.dumps({"result": make_result(case_id="c1").model_dump()}, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    records = replay_records([str(results)], {"c1": make_case(id="c1")}, _StubJudge(("rule", "", "low", True, True)))
    assert records[0]["category"] == CATEGORY_NOT_RECOMPUTABLE
    assert records[0]["why"] == "missing_trace"


def test_build_regression_binds_fingerprint_and_counts(tmp_path):
    records = [
        {"run": "r1", "case": "c1", "category": CATEGORY_LOOSENED},
        {"run": "r1", "case": "c2", "category": CATEGORY_SAME},
        {"run": "r1", "case": "c3", "category": CATEGORY_LLM_DEPENDENT},
    ]
    report = build_regression(records, runs=["r1/a", "r1/b"], generated_at="2026-12-22 10:00:00")
    assert report["regression_id"].startswith("creg-20261222-")
    assert report["by_category"][CATEGORY_LOOSENED] == 1
    assert report["loosened"] == ["r1::c1"]
    assert report["llm_dependent"] == 1
    assert report["replayable"] == 2  # 3 记录 - 1 llm_dependent - 0 not_recomputable
    # 判据身份接线：P0-2 指纹与当前代际必须出现在报告里（缺任一即报告失去可追溯性）。
    assert report["judge_fingerprint_after"] and report["judge_fingerprint_after"].startswith("sha256:")
    assert report["dataset_epoch"] == "06cdcd5b48467706"
