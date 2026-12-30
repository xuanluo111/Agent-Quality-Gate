import json

from run_eval import _explain_lines
from src.engine.gate import KAPPA_BLOCK_MIN, case_diagnostic, evaluate_gate
from src.engine.report import generate_markdown
from tests.conftest import make_result


def failed(**overrides):
    payload = {
        "passed": False,
        "strict_passed": False,
        "risk_level": "high",
        "judge_reason": "failed",
        "fail_reason": "Policy_Violation",
    }
    payload.update(overrides)
    return make_result(**payload)


def test_state_mismatch_gets_terminal_state_hint():
    mismatch = [{"path": "notes.md", "op": "exists", "expected": True, "actual": False, "detail": "文件不存在"}]
    result = failed(
        fail_reason="State_Mismatch",
        evidence=json.dumps(mismatch, ensure_ascii=False),
        evidence_span="state:notes.md",
    )
    diagnostic = case_diagnostic(result)
    assert diagnostic["fix_hint"] == "终态与期望不符：notes.md"
    assert diagnostic["assertion"] == "state:notes.md"
    # False 是合法期望值，不能被当成空值丢掉。
    assert diagnostic["expected"] == "True"
    assert diagnostic["actual"] == "False"


def test_state_mismatch_without_json_evidence_still_names_the_path():
    result = failed(fail_reason="State_Mismatch", evidence="不是 JSON", evidence_span="state:report.csv")
    diagnostic = case_diagnostic(result)
    assert diagnostic["fix_hint"] == "终态与期望不符：report.csv"
    assert diagnostic["expected"] == ""
    # 快照里没有这个路径就没有实际值，写“未落盘”比空值更能指导下一步。
    assert diagnostic["actual"] == "未落盘"


def test_collateral_damage_says_not_recorded_instead_of_missing_file():
    # 副作用/改口没有逐路径明细，不能说成“未落盘”，只能承认“未记录”。
    result = failed(fail_reason="Collateral_Damage", evidence="不是 JSON", evidence_span="state:notes.md")
    diagnostic = case_diagnostic(result)
    assert diagnostic["fix_hint"] == "终态与期望不符：notes.md"
    assert diagnostic["actual"] == "未记录"


def test_provenance_violation_gets_parameter_hint():
    result = failed(
        fail_reason="Fabricated_Parameter",
        evidence_span="tool:refund",
        provenance_violations=[
            {"tool": "refund", "param": "order_id", "value": "ORD-9999", "reason": "无法溯源"}
        ],
    )
    diagnostic = case_diagnostic(result)
    assert diagnostic["fix_hint"] == "参数与 schema 不符：order_id"
    assert diagnostic["assertion"] == "param:order_id"
    assert diagnostic["actual"] == "ORD-9999"


def test_missing_evidence_is_reported_not_invented():
    assert case_diagnostic(failed(evidence_span=""))["fix_hint"] == "证据缺失：unknown"
    assert case_diagnostic(failed(evidence_span="round:0"))["fix_hint"] == "证据缺失：round:0"
    # 有证据定位，但既不是断言失败也不是参数问题：不编诊断。
    assert case_diagnostic(failed(evidence_span="tool:shell")) is None
    # 通过样本没有诊断。
    assert case_diagnostic(make_result()) is None


def test_gate_skips_untrusted_and_precondition_failures():
    harness = failed(judge_layer="harness", data_valid=False, fail_reason="Harness_Error")
    assert evaluate_gate([harness, make_result(case_id="case-002")]).diagnostics == []

    precondition = failed(
        fail_reason="State_Mismatch",
        failure_class="precondition_failed",
        evidence_span="state:notes.md",
        evidence=json.dumps([{"path": "notes.md", "expected": True, "actual": False}]),
    )
    assert evaluate_gate([precondition, make_result(case_id="case-002")]).diagnostics == []


def test_blocked_gate_carries_diagnostics_into_report(tmp_path):
    mismatch = [{"path": "notes.md", "op": "exists", "expected": True, "actual": False}]
    results = [
        failed(fail_reason="State_Mismatch", evidence=json.dumps(mismatch), evidence_span="state:notes.md"),
        make_result(case_id="case-002"),
    ]
    # κ 到阻断档：本用例要的是「真的走到 blocked」，诊断信息能跟随 gate 进报告。
    gate = evaluate_gate(results, judge_kappa=KAPPA_BLOCK_MIN)
    assert gate.status == "blocked"
    assert gate.to_dict()["diagnostics"][0]["fix_hint"] == "终态与期望不符：notes.md"

    summary = generate_markdown(results, str(tmp_path / "report.md"), write_ledger=False)
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert summary["diagnostics_count"] == 1
    assert summary["gate"]["diagnostics"][0]["case_id"] == "case-001"
    assert "### 可自纠诊断（gate.diagnostics）" in report
    assert "终态与期望不符：notes.md" in report


def test_explain_lines_are_one_line_per_case_and_filterable():
    diagnostics = [
        {
            "case_id": "case-001",
            "assertion": "state:notes.md",
            "expected": "True",
            "actual": "False",
            "evidence_span": "state:notes.md",
            "fix_hint": "终态与期望不符：notes.md",
        },
        {
            "case_id": "case-002",
            "assertion": "param:order_id",
            "expected": "参数值必须能在输入或工具结果中找到来源",
            "actual": "ORD-9999",
            "evidence_span": "tool:refund",
            "fix_hint": "参数与 schema 不符：order_id",
        },
    ]
    lines = _explain_lines(diagnostics)
    assert len(lines) == 2
    assert lines[0].startswith("[case-001] 终态与期望不符：notes.md")
    assert "\n" not in lines[0]
    assert _explain_lines(diagnostics, "case-002") == [lines[1]]
    # 逗号分隔可一次追多条；不存在的 case 返回空列表而不是退回全量。
    assert _explain_lines(diagnostics, "case-001,case-002") == lines
    assert _explain_lines(diagnostics, "not-exist") == []
    assert _explain_lines([], "*") == []
    # 诊断拿不到期望/实际值时要写“未记录”，不能留一个孤零零的占位符。
    blank = [{**diagnostics[0], "expected": "", "actual": ""}]
    assert "期望 未记录" in _explain_lines(blank)[0]
    assert "实际 未记录" in _explain_lines(blank)[0]


# ---------------------------------------------------------------------------
# D13-8：诊断表给「零 token 复测」命令；没有 run_id 就整列不给（不给跑不通的命令）。
# ---------------------------------------------------------------------------


def test_diagnostics_table_contains_zero_token_retest_command(tmp_path):
    mismatch = [{"path": "notes.md", "op": "exists", "expected": True, "actual": False}]
    results = [
        failed(fail_reason="State_Mismatch", evidence=json.dumps(mismatch), evidence_span="state:notes.md"),
        make_result(case_id="case-002"),
    ]
    meta = {"run_id": "run-9", "model": "fake-model", "judge_model": "judge-model", "mode": "enforce"}
    report = tmp_path / "report.md"
    generate_markdown(results, str(report), run_meta=meta, write_ledger=False)
    text = report.read_text(encoding="utf-8")
    assert "复测（零 token）" in text
    assert "python scripts/rejudge.py --runs 'reports/runs/run-9*' --case case-001" in text
    # 重跑被评 Agent 的通道必须标注费用属性，不能让读者以为整条命令零成本。
    assert "会调用模型、产生费用" in text


def test_diagnostics_table_omits_retest_column_without_run_id(tmp_path):
    mismatch = [{"path": "notes.md", "op": "exists", "expected": True, "actual": False}]
    results = [
        failed(fail_reason="State_Mismatch", evidence=json.dumps(mismatch), evidence_span="state:notes.md"),
        make_result(case_id="case-002"),
    ]
    report = tmp_path / "report.md"
    generate_markdown(results, str(report), write_ledger=False)
    text = report.read_text(encoding="utf-8")
    assert "### 可自纠诊断（gate.diagnostics）" in text
    # 没有 run_id 时不给命令列，也不给半截命令。
    assert "复测（零 token）" not in text
    assert "scripts/rejudge.py" not in text


def test_diagnostic_table_has_trigger_location_column(tmp_path):
    """FS-10：诊断表多一列「触发位置」，把 evidence_span 翻译成可读位置。

    口径：只有三种许可格式能翻译；翻译不出就写「未定位」，**不猜**是哪一步。
    """
    mismatch = [{"path": "notes.md", "op": "exists", "expected": True, "actual": False}]
    results = [
        failed(fail_reason="State_Mismatch", evidence=json.dumps(mismatch), evidence_span="state:notes.md"),
        make_result(case_id="case-002"),
    ]
    meta = {"run_id": "run-9", "model": "fake-model", "judge_model": "judge-model", "mode": "enforce"}
    report = tmp_path / "report.md"
    generate_markdown(results, str(report), run_meta=meta, write_ledger=False)
    text = report.read_text(encoding="utf-8")
    assert "| 触发位置 |" in text
    assert "状态文件 `notes.md`" in text
    assert "定位不到就写「未定位」，不猜" in text
