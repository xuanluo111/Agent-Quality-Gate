"""P1-4 判据修订回归回放脚本的单元测试（零模型、只读）。

重点钉「分类正确 + 保守归因 + 只读 + 编号确定性」，不依赖真实 run 落盘件：
- classify_flip 十个桶一一对号（含 strict None 回落 passed 的 gate 口径）；
- new 为 None 时按历史层分三路 llm_dependent / undeterminized / other_layer，都不算翻正；
- replay_records 用桩 judge 走通、且不改 results.jsonl 字节；
- regression_id 确定性（同输入同 id，翻转集合变则变）。
"""
import json
from types import SimpleNamespace

from criterion_regression import (
    CATEGORY_LOOSENED,
    CATEGORY_LLM_DEPENDENT,
    CATEGORY_OTHER_LAYER,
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
    # 当前规则层不再判定：旧出自 llm → 不可复判；旧出自 rule → 确定性放松；旧出自其他层 → 不可复判。
    # 三者都不算翻正/翻负（纪律 1：不拿「没翻红」冒充「复判过且没问题」）。
    assert classify_flip(_view(layer="llm"), None) == CATEGORY_LLM_DEPENDENT
    assert classify_flip(_view(layer="rule"), None) == CATEGORY_UNDETERMINIZED
    # 非 rule/llm 层（trajectory/jcv_audit/local_fallback…）：规则层不判定是常态，
    # 不是「确定性放松」——历史上曾被误记进 undeterminized，把无问题条目摆进「须人工看」的桶。
    for layer in ("trajectory", "jcv_audit", "local_fallback", "harness"):
        assert classify_flip(_view(layer=layer), None) == CATEGORY_OTHER_LAYER


def test_other_layer_is_not_counted_as_replayable_or_loosened():
    # other_layer 与 llm_dependent 同属「离线不可复判」侧：不进 loosened/tightened，
    # 也不计入可复判条数——把它算进可复判就是拿「没复判」冒充「复判过」。
    records = [
        {"run": "r1", "case": "c1", "category": CATEGORY_LOOSENED},
        {"run": "r1", "case": "c2", "category": CATEGORY_OTHER_LAYER},
        {"run": "r1", "case": "c3", "category": CATEGORY_LLM_DEPENDENT},
    ]
    report = build_regression(records, runs=["r1/a"], generated_at="2026-12-23 10:00:00")
    assert report["other_layer"] == 1
    assert report["loosened"] == ["r1::c1"]  # 只有真的翻正才进清单
    assert report["tightened"] == []
    # 3 记录 - 1 llm_dependent - 1 other_layer = 1 条可复判
    assert report["replayable"] == 1
    # other_layer 不进编号签名（与 other 不可复判桶同档）→ 归类变化不另起编号
    base = _regression_id("20261223", [records[0]])
    assert _regression_id("20261223", records) == base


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
        self.calls = 0

    def _rule_based(self, case, trace):
        self.calls += 1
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


def test_replay_records_workspace_missing_is_not_recomputable(tmp_path):
    """工作区不在盘时不得被伪造成「判据变严」。

    `op=equals` 断言要读现场文件正文；文件读不到时规则层按未达期望处理，
    会把一批条目伪造成 tightened（实测 12-14 场 tightened=54，全是这条成因）。
    这里必须在进规则层之前短路为不可复判。
    """
    from criterion_regression import CATEGORY_NOT_RECOMPUTABLE

    results = tmp_path / "results.jsonl"
    stored = make_result(case_id="c1", judge_layer="rule", passed=True, strict_passed=True).model_dump()
    trace = make_trace(case_id="c1", execution_workspace="workspace/never-created").model_dump()
    _write_results(results, stored, trace)
    case = make_case(id="c1", state_assertions=[{"path": "result.txt", "op": "equals", "value": "UNKNOWN"}])
    # 桩判据若被调用会给出「判挂」结论——不短路的话这条就会被记成 tightened。
    judge = _StubJudge(("rule", "State_Mismatch", "high", False, False))

    records = replay_records([str(results)], {"c1": case}, judge, workspace_root=str(tmp_path))
    assert records[0]["category"] == CATEGORY_NOT_RECOMPUTABLE
    assert records[0]["why"] == "workspace_missing"
    assert judge.calls == 0  # 短路：根本不进规则层重放


def test_workspace_missing_scope_is_narrow():
    """只有「读文件正文的断言 + 工作区不在盘」才算缺失；其余不猜、不误伤。"""
    from criterion_regression import _workspace_missing

    exists_case = make_case(id="c1", state_assertions=[{"path": "result.txt", "op": "exists"}])
    equals_case = make_case(id="c2", state_assertions=[{"path": "result.txt", "op": "equals", "value": "x"}])
    # `contains` 与 `equals` 一样要读文件正文——只挡 equals 会漏掉这一族
    # （实测漏网 4 条：curated-state-summary-001 / -collateral / -provenance-traceable / -correction-estimate）。
    contains_case = make_case(id="c3", state_assertions=[{"path": "summary.md", "op": "contains", "value": "y"}])
    missing = {"execution_workspace": "workspace/never-created"}
    # 只靠 trace 快照就能判的断言（exists/sha256）不受工作区缺失影响。
    assert _workspace_missing(exists_case, missing, ".") is False
    assert _workspace_missing(equals_case, missing, ".") is True
    assert _workspace_missing(contains_case, missing, ".") is True
    # trace 没记工作区 → 不猜，按原样重放。
    assert _workspace_missing(equals_case, {}, ".") is False


def test_workspace_missing_uses_absolute_path_when_present(tmp_path):
    """trace 记了绝对工作区路径时按绝对路径判在盘，不受 workspace_root 影响。"""
    from criterion_regression import _workspace_missing

    ws = tmp_path / "ws"
    ws.mkdir()
    equals_case = make_case(id="c1", state_assertions=[{"path": "result.txt", "op": "equals", "value": "x"}])
    assert _workspace_missing(equals_case, {"execution_workspace": str(ws)}, "/nonexistent-root") is False
    assert _workspace_missing(equals_case, {"execution_workspace": str(tmp_path / "gone")}, "/nonexistent-root") is True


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
