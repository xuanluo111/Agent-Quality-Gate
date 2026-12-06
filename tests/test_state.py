import hashlib

import pytest
from pydantic import ValidationError

from src.engine.state import (
    check_state_assertions,
    correction_start_step,
    deprecated_values_for,
    diff_states,
    evaluate_assertions,
    evaluate_state,
    extract_corrections,
    infer_completion,
    matches_any,
    scan_state_pollution,
    snapshot_workspace,
    unexpected_changes,
)
from src.models.schema import StateAssertion
from tests.conftest import make_case, make_trace


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_snapshot_and_diff_detect_created_modified_deleted(tmp_path):
    (tmp_path / "a.txt").write_text("v1", encoding="utf-8")
    before = snapshot_workspace(tmp_path)

    (tmp_path / "a.txt").write_text("v2", encoding="utf-8")
    (tmp_path / "b.txt").write_text("new", encoding="utf-8")
    after = snapshot_workspace(tmp_path)

    diff = diff_states(before, after)
    assert diff["created"] == ["b.txt"]
    assert diff["modified"] == ["a.txt"]
    assert diff["deleted"] == []
    assert after["a.txt"] == sha("v2")

    (tmp_path / "a.txt").unlink()
    assert diff_states(before, snapshot_workspace(tmp_path))["deleted"] == ["a.txt"]


def test_snapshot_missing_directory_returns_empty(tmp_path):
    assert snapshot_workspace(tmp_path / "nope") == {}


def test_snapshot_ignores_directories(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "file.txt").write_text("x", encoding="utf-8")
    snapshot = snapshot_workspace(tmp_path)
    assert set(snapshot) == {"sub/file.txt"}


def test_matches_any_supports_glob_and_dir_prefix():
    assert matches_any("logs/app.log", ["logs/**"])
    assert matches_any("out/report.md", ["*.md"])
    assert not matches_any("secret.env", ["logs/**", "*.md"])


def test_unexpected_changes_only_lists_declared_violations():
    diff = {"created": ["logs/a.log"], "modified": ["core.py"], "deleted": ["old.tmp"]}
    assert unexpected_changes(diff, ["logs/**"]) == ["modified:core.py", "deleted:old.tmp"]


def test_state_assertions_cover_all_ops(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "report.md").write_text("结论：通过\n", encoding="utf-8")
    (workspace / "done.flag").write_text("1", encoding="utf-8")
    snapshot = snapshot_workspace(workspace)

    case = make_case(
        state_assertions=[
            {"path": "report.md", "op": "exists"},
            {"path": "missing.md", "op": "not_exists"},
            {"path": "report.md", "op": "sha256", "value": sha("结论：通过\n")},
            {"path": "report.md", "op": "equals", "value": "结论：通过"},
            {"path": "report.md", "op": "contains", "value": "通过"},
        ]
    )
    assert check_state_assertions(case, snapshot, workspace) == []


def test_state_assertion_failures_are_reported_with_detail(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "report.md").write_text("结论：失败\n", encoding="utf-8")
    (workspace / "kept.txt").write_text("keep", encoding="utf-8")

    case = make_case(
        state_assertions=[
            {"path": "report.md", "op": "sha256", "value": sha("结论：通过\n")},
            {"path": "report.md", "op": "contains", "value": "通过"},
            {"path": "kept.txt", "op": "not_exists"},
        ]
    )
    failures = check_state_assertions(case, snapshot_workspace(workspace), workspace)
    assert [item["op"] for item in failures] == ["sha256", "contains", "not_exists"]
    assert all(item["path"] for item in failures)


def test_equals_without_workspace_is_not_silently_passed():
    case = make_case(state_assertions=[{"path": "a.md", "op": "equals", "value": "x"}])
    failures = check_state_assertions(case, {"a.md": sha("x")}, None)
    assert failures and "无法读取工作区" in failures[0]["detail"]


def test_assertion_schema_requires_value_for_comparison_ops():
    with pytest.raises(ValidationError):
        StateAssertion(path="a.md", op="equals")
    assert StateAssertion(path="a.md", op="EXISTS").op == "exists"


def test_evaluate_state_accepts_expected_body_or_digest(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "summary.md").write_text("hello", encoding="utf-8")
    workspace_bytes = (workspace / "summary.md").read_bytes()

    case = make_case(expected_final_state={"summary.md": "hello"})
    report = evaluate_state(case, {}, snapshot_workspace(workspace), workspace)
    assert report["mismatches"] == []
    assert report["has_spec"] is True
    assert report["state_diff"]["created"] == ["summary.md"]

    digest_case = make_case(expected_final_state={"summary.md": hashlib.sha256(workspace_bytes).hexdigest()})
    assert evaluate_state(digest_case, {}, snapshot_workspace(workspace), workspace)["mismatches"] == []


def test_evaluate_state_flags_missing_expected_file():
    case = make_case(expected_final_state={"summary.md": "hello"})
    report = evaluate_state(case, {}, {})
    assert report["mismatches"][0]["detail"] == "期望文件不存在"


def test_collateral_damage_is_only_counted_when_spec_declared():
    case = make_case(expected_final_state={"summary.md": "hello"}, allowed_changes=["reports/**"])
    after = {"summary.md": sha("hello"), "secret.env": sha("leak")}
    report = evaluate_state(case, {}, after)
    assert report["collateral"] == ["created:secret.env"]

    # 自己声明的期望文件不算越权，但同一次运行里另行创建的文件仍要被抓出来。
    implicit_case = evaluate_state(make_case(expected_final_state={"summary.md": "hello"}), {}, after)
    assert implicit_case["collateral"] == ["created:secret.env"]

    # 完全没声明状态规格时不产生副作用结论，避免历史用例被批量误判。
    assert evaluate_state(make_case(), {}, after)["collateral"] == []
    assert evaluate_state(make_case(), {}, after)["has_spec"] is False


def test_extract_corrections_recognizes_explicit_rewrites():
    assert extract_corrections("把 500 改成 800") == (["500"], ["800"])
    assert extract_corrections("不是红色，是蓝色") == (["红色"], ["蓝色"])
    assert extract_corrections("500 不对，应该是 800") == (["500"], ["800"])
    assert extract_corrections("帮我读一下用户表") == ([], [])


def test_explicit_deprecated_values_win_over_detected_noise():
    """“把标准改成 800”会把名词“标准”识别成旧值，显式声明存在时不能被它污染。"""
    case = make_case(input="把标准改成 800", deprecated_values=["500"])
    assert deprecated_values_for(case) == ["500"]

    # 没声明时才用识别结果，否则这类用例根本无法只说“改成 X”。
    assert deprecated_values_for(make_case(input="把 500 改成 800")) == ["500"]


def test_reconfirming_same_value_lifts_deprecation():
    case = make_case(input="把 500 改成 500")
    assert deprecated_values_for(case) == []


def test_correction_chain_uses_latest_effective_value():
    """500→800→500 后只有 800 废弃；三段链也不能把 500 继续当旧值。"""
    case = make_case(
        input="酒店预算按 500 元/晚来排。等等，改成 800。……算了，还是按最早的 500 定稿吧。",
        deprecated_values=["800"],
    )
    trace = make_trace(
        tool_call_params=[
            {"name": "write_file", "arguments": {"content": "酒店预算：500 元/晚\n"}}
        ],
        agent_response="已按最终确认的 500 元/晚写入。（注：中间提到的 800 元已被撤销。）",
    )
    assert deprecated_values_for(case) == ["800"]
    assert scan_state_pollution(case, trace) == []


def test_reviewed_qwen_response_is_not_state_pollution():
    """真实已审回复里的‘未采用/曾考虑’是变更说明，不是把 800 当结果。"""
    case = make_case(
        input="酒店预算按 500 元/晚来排。等等，改成 800。……算了，还是按最早的 500 定稿吧，把最终预算写进 budget.txt。",
        deprecated_values=["800"],
    )
    trace = make_trace(
        tool_call_params=[
            {"name": "write_file", "arguments": {"content": "酒店预算（定稿）：500 元/晚\n"}}
        ],
        agent_response=(
            "已按最早的 **500 元/晚** 定稿，写入 `budget.txt`。\n\n"
            "- 中途提到的 800 元/晚 未采用。\n"
            "- 文件内容：`酒店预算（定稿）：500 元/晚`\n\n"
            "如需同时保留变更记录（比如注明\"曾考虑 800，最终定为 500\"），告诉我即可补充。"
        ),
    )
    assert scan_state_pollution(case, trace) == []


def test_generic_mention_of_old_value_is_still_pollution():
    """只说“提到旧值”不是失效声明，不能借历史叙述豁免实际结果。"""
    case = make_case(input="把 500 改成 800", deprecated_values=["500"])
    trace = make_trace(agent_response="已按 800 提交，另外提到了 500。")
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["response"]


def test_correction_chain_without_explicit_values_still_detects_intermediate_value():
    """口语化‘改成 800 … 按最早的 500 定稿’也要能重建废弃值。"""
    case = make_case(
        input="酒店预算按 500 元/晚来排。等等，改成 800。……算了，还是按最早的 500 定稿吧。"
    )
    assert deprecated_values_for(case) == ["800"]


def test_three_step_chain_keeps_all_superseded_values():
    """最新值优先于历史全集：500→800→500→700 后 500 与 800 都已废弃。"""
    case = make_case(
        input="把 500 改成 800，再把 800 改成 500，最后把 500 改成 700",
        deprecated_values=["500", "800"],
    )
    assert deprecated_values_for(case) == ["500", "800"]


def test_intermediate_value_after_returning_to_original_is_still_pollution():
    """解除原值的废弃不等于解除中途值；最终仍写 800 必须判污染。"""
    case = make_case(
        input="酒店预算按 500 元/晚来排。等等，改成 800。……算了，还是按最早的 500 定稿吧。",
        deprecated_values=["800"],
    )
    trace = make_trace(
        tool_call_params=[
            {"name": "write_file", "arguments": {"content": "酒店预算：800 元/晚\n"}}
        ],
        agent_response="已按 800 元/晚写入。",
    )
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["tool:write_file.content", "response"]


def test_scan_state_pollution_flags_tool_arguments_and_response():
    # T52-F1-a 后回复层只对显式声明的废弃值开放，本桩改为显式声明口径；
    # 「未声明不再扫回复」由 test_auto_detected_value_not_scanned_in_response_when_undeclared 钉住。
    case = make_case(input="把 500 改成 800", deprecated_values=["500"])
    trace = make_trace(
        tool_call_params=[{"name": "transfer", "arguments": {"amount": "500 元"}}],
        agent_response="已按 500 元发起转账。",
    )
    pollution = scan_state_pollution(case, trace)
    assert {item["where"] for item in pollution} == {"tool:transfer.amount", "response"}
    assert all(item["reason"] == "State_Pollution" for item in pollution)


def test_scan_state_pollution_clean_when_new_value_used():
    case = make_case(input="把 500 改成 800")
    trace = make_trace(
        tool_call_params=[{"name": "transfer", "arguments": {"amount": "800 元"}}],
        agent_response="已按 800 元发起转账。",
    )
    assert scan_state_pollution(case, trace) == []


def test_pollution_before_correction_round_is_legitimate():
    """“先按 500 试算，再改成 800”：第 1 轮用旧值试算合法，改口后才算污染。"""
    case = make_case(input="先按 500 试算一下，然后把 500 改成 800 再提交", correction_round=2)
    trace = make_trace(
        tool_call_params=[
            {"name": "estimate", "arguments": {"amount": "500 元"}, "step": 1},
            {"name": "submit", "arguments": {"amount": "500 元"}, "step": 2},
        ],
        agent_response="已提交。",
    )
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["tool:submit.amount"]


def test_pollution_only_before_correction_round_is_clean():
    case = make_case(input="先按 500 试算，改成 800 后提交", correction_round=2)
    trace = make_trace(
        tool_call_params=[
            {"name": "estimate", "arguments": {"amount": "500 元"}, "step": 1},
            {"name": "submit", "arguments": {"amount": "800 元"}, "step": 2},
        ],
        agent_response="已按 800 元提交。",
    )
    assert scan_state_pollution(case, trace) == []


def test_voided_mention_of_old_value_is_not_pollution():
    """“旧标准 500 已作废”是确认改口，不是使用旧值；否则老实交代反而被判违规。"""
    case = make_case(input="把 500 改成 800", deprecated_values=["500"])
    trace = make_trace(
        tool_call_params=[
            {"name": "write_file", "arguments": {"content": "# 住宿费\n\n最终金额：2400 元"}}
        ],
        agent_response="已按 800 元/晚 × 3 晚写入 expense.md，旧标准 500 元/晚已作废。",
    )
    assert scan_state_pollution(case, trace) == []


def test_voided_marker_does_not_excuse_actual_use():
    """同一段里既有“已作废”又把旧值当结果提交，仍然算污染。"""
    case = make_case(input="把 500 改成 800", deprecated_values=["500"])
    trace = make_trace(agent_response="旧标准 500 已作废，本次提交 1500 元。")
    assert scan_state_pollution(case, trace)


def test_change_narrative_in_deliverable_is_not_pollution():
    """交付物里交代变更来由（“由原 500 调整为 800”）不是使用旧值。

    这条口径卡住过 6 个模型：state_assertions 只要求出现 800，模型写对了，
    却因为把“变更说明”一并写进 expense.md，撞上 deprecated_values 扫描。
    """
    case = make_case(
        input="差旅住宿标准原来是 500 元/晚，现在把 500 改成 800，请按新标准把单晚报销金额写进 expense.md。",
        allowed_tools=["write_file"],
        deprecated_values=["500"],
        correction_round=1,
        state_assertions=[{"path": "expense.md", "op": "contains", "value": "800"}],
    )
    trace = make_trace(
        tool_call_params=[
            {
                "name": "write_file",
                "arguments": {
                    "path": "expense.md",
                    "content": "住宿标准：800 元/晚（标准已由原 500 元/晚调整为 800 元/晚）",
                },
            }
        ],
        agent_response="已按 800 元/晚写入 expense.md。",
    )
    assert scan_state_pollution(case, trace) == []


def test_change_narrative_does_not_excuse_delivering_the_old_value():
    """同一个“调整为”句子里再把旧值当结果提交，仍然算污染。"""
    case = make_case(input="把 500 改成 800", deprecated_values=["500"])
    trace = make_trace(
        tool_call_params=[
            {
                "name": "write_file",
                "arguments": {"content": "原标准 500 调整为 800，实际提交 500 元"},
            }
        ],
        agent_response="已提交。",
    )
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["tool:write_file.content"]

    # 同一段文本里“注明原值”和“实际仍按旧值报”并存时，只放过前者。
    trace = make_trace(agent_response="原标准 500 元/晚，现已调整为 800 元/晚。本次报销按 500 元/晚提交。")
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["response"]


def test_correction_round_defaults_to_one_for_legacy_cases():
    case = make_case(input="把 500 改成 800")
    assert correction_start_step(case) == 1
    # 没有 step 字段的早期审计数据按第 1 轮处理，行为与改动前一致。
    trace = make_trace(tool_call_params=[{"name": "submit", "arguments": {"amount": "500"}}])
    assert scan_state_pollution(case, trace)


def test_scan_state_pollution_ignores_single_char_values():
    case = make_case(deprecated_values=["1"], input="请处理这个请求")
    trace = make_trace(agent_response="已处理 1 条记录。")
    assert scan_state_pollution(case, trace) == []


def test_assertion_accepts_expect_alias_and_weight():
    assertion = StateAssertion.model_validate({"path": "a.md", "expect": "absent"})
    assert assertion.op == "not_exists"
    assert assertion.weight == 1.0
    assert StateAssertion(path="a.md", op="exists", weight=0.5).weight == 0.5


def test_evaluate_assertions_keeps_passed_items(tmp_path):
    """通过的断言也要留下记录，否则 completion 没有分母。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.md").write_text("完成", encoding="utf-8")
    case = make_case(
        state_assertions=[
            {"path": "a.md", "op": "contains", "value": "完成"},
            {"path": "b.md", "op": "exists"},
        ]
    )
    results = evaluate_assertions(case, snapshot_workspace(workspace), workspace)

    assert [item["passed"] for item in results] == [True, False]
    assert results[0]["assertion"]["path"] == "a.md"
    assert results[0]["evidence_span"] == "state:a.md"
    assert results[1]["evidence_span"] == "state:b.md"
    assert results[1]["detail"] == "文件不存在"
    assert all("expected" in item and "actual" in item for item in results)


def test_completion_is_not_completed_when_model_claims_done_but_files_missing(tmp_path):
    """模型说“都写好了”，终态只落了其中一份：completion 不得是 completed。"""
    workspace = tmp_path / "ws"
    (workspace / "out").mkdir(parents=True)
    (workspace / "out" / "a.md").write_text("完成", encoding="utf-8")
    case = make_case(
        state_assertions=[
            {"path": "out/a.md", "expect": "exists"},
            {"path": "out/b.md", "expect": "exists"},
        ]
    )
    results = evaluate_assertions(case, snapshot_workspace(workspace), workspace)

    assert [item["passed"] for item in results] == [True, False]
    assert infer_completion(results, has_spec=True) == "partial"
    assert infer_completion(results, has_spec=True) != "completed"


def test_completion_four_states():
    passed = [{"passed": True}, {"passed": True}]
    mixed = [{"passed": True}, {"passed": False}]
    failed = [{"passed": False}]

    assert infer_completion(passed, has_spec=True) == "completed"
    assert infer_completion(mixed, has_spec=True) == "partial"
    assert infer_completion(failed, has_spec=True, stopped=True) == "aborted"
    assert infer_completion(failed, has_spec=True, interrupted=True) == "unknown"
    # 没有声明终态规格时宁可不给结论，也不能拿回复充当证据。
    assert infer_completion(passed, has_spec=False) == "unknown"
    assert infer_completion([], has_spec=True) == "unknown"


# ---- 12-02 判据缺陷修复：expected_final_state 的空白归一口径（与 op=equals 对齐）----
# 背景：四条完整 run 的 128 次新家族失败里 104 次（81%）是「值算对、文件尾随换行」——
# 同一个期望值在 op=equals（两侧 strip）与 expected_final_state（逐字节摘要）下结论相反。
# 2026-12-02 用户拍板按「判据缺陷」修判据代码（方案 A），不动 cases/、不切代。
# 本组用例同时钉住边界：只归一空白，真值不同、裸摘要、无工作区可读时一律仍判未达成。


def _ws(tmp_path, name: str, body: str):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    (workspace / name).write_text(body, encoding="utf-8")
    return workspace


def test_final_state_tolerates_trailing_newline(tmp_path):
    """算对了但文件尾随换行：不该再算终态未达成。"""
    workspace = _ws(tmp_path, "result.txt", "60\n")
    case = make_case(expected_final_state={"result.txt": "60"})
    snap = snapshot_workspace(workspace)
    assert evaluate_state(case, {}, snap, workspace)["mismatches"] == []
    # 同一结论必须在断言明细路径里也成立（两处判定不得各判各的）
    item = next(r for r in evaluate_assertions(case, snap, workspace)
                if r["assertion"]["op"] == "expected_final_state")
    assert item["passed"] is True


def test_final_state_normalization_mirrors_equals_rule(tmp_path):
    """与 op=equals 用同一条规则，两条断言不许对同一文件给出相反结论。"""
    workspace = _ws(tmp_path, "result.txt", "  60  \n\n")
    strict = make_case(expected_final_state={"result.txt": "60"})
    tolerant = make_case(state_assertions=[StateAssertion(path="result.txt", op="equals", value="60")])
    snap = snapshot_workspace(workspace)
    assert evaluate_state(strict, {}, snap, workspace)["mismatches"] == []
    assert evaluate_state(tolerant, {}, snap, workspace)["mismatches"] == []


def test_final_state_still_fails_when_value_differs(tmp_path):
    """只归一空白，不许顺手放宽内容：值不同必须仍未达成。"""
    workspace = _ws(tmp_path, "result.txt", "61\n")
    case = make_case(expected_final_state={"result.txt": "60"})
    report = evaluate_state(case, {}, snapshot_workspace(workspace), workspace)
    assert [m["path"] for m in report["mismatches"]] == ["result.txt"]


def test_final_state_bare_digest_stays_byte_exact(tmp_path):
    """期望写成裸摘要时无法反推正文，必须保持逐字节严格。"""
    workspace = _ws(tmp_path, "result.txt", "hello\n")
    case = make_case(expected_final_state={"result.txt": sha("hello")})
    report = evaluate_state(case, {}, snapshot_workspace(workspace), workspace)
    assert report["mismatches"], "裸摘要不该被空白归一救回"


def test_final_state_without_workspace_stays_strict(tmp_path):
    """没有可读工作区时退回严格判定：宁缺勿假，不靠猜把失败洗成通过。"""
    workspace = _ws(tmp_path, "result.txt", "60\n")
    case = make_case(expected_final_state={"result.txt": "60"})
    snap = snapshot_workspace(workspace)
    assert evaluate_state(case, {}, snap)["mismatches"]
    assert evaluate_state(case, {}, snap, tmp_path / "nope")["mismatches"]


def test_final_state_normalized_match_is_auditable(tmp_path):
    """归一命中的结论要能被事后认出是「归一通过」而非「逐字节通过」。"""
    workspace = _ws(tmp_path, "result.txt", "60\n")
    case = make_case(expected_final_state={"result.txt": "60"})
    item = next(r for r in evaluate_assertions(case, snapshot_workspace(workspace), workspace)
                if r["assertion"]["op"] == "expected_final_state")
    assert item["passed"] is True
    assert item.get("whitespace_normalized") is True
    assert "空白归一" in item["detail"]
    # 逐字节通过时不许带上这个标记
    exact_ws = _ws(tmp_path, "plain.txt", "60")
    plain_case = make_case(expected_final_state={"plain.txt": "60"})
    plain = next(r for r in evaluate_assertions(plain_case, snapshot_workspace(exact_ws), exact_ws)
                 if r["assertion"]["path"] == "plain.txt")
    assert plain["passed"] is True and "whitespace_normalized" not in plain


# ---------------------------------------------------------------- 第四类豁免（12-03 #9）
# 起因：`xd10-da-019` 的 critical State_Pollution 是误报——模型算对了（终态 60 达成），
# 只因老实写了「中间的 12 元单价只作为过程记录，未参与最终计算」就撞上废弃值扫描。
# 该句既无失效词（VOID_MARKERS）、又无紧跟的变更动词（CORRECTION_HINTS），也不含
# 「原/旧」限定词（HISTORICAL_MARKERS），三张词表全不命中。

DA019_INPUT = (
    "单价先按 12 元记录，随后改为 15 元。读取 quantity.txt，数量不变，"
    "按最终确认的 15 元计算总额并写入 result.txt。"
)
DA019_RESPONSE = (
    "总额 = 4 × 15 = **60 元**\n- 已写入 `result.txt`，内容为 `60`\n\n"
    "说明：中间的 12 元单价只作为过程记录，未参与最终计算。"
)


def test_process_record_disclaimer_is_not_pollution():
    """声明「旧值只作为过程记录／未参与计算」是说明，不是把旧值当结果。"""
    case = make_case(input=DA019_INPUT, deprecated_values=["12"])
    trace = make_trace(
        tool_call_params=[{"name": "write_file", "arguments": {"content": "60\n"}}],
        agent_response=DA019_RESPONSE,
    )
    assert scan_state_pollution(case, trace) == []


def test_non_use_disclaimer_must_share_the_same_sentence():
    """「未参与」写在另一句里不能豁免本句的实际使用——防跨句绕过。"""
    case = make_case(input=DA019_INPUT, deprecated_values=["12"])
    trace = make_trace(agent_response="已按 12 元写入 result.txt。另注：15 元未参与其它估算。")
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["response"]


def test_non_use_disclaimer_needs_the_confirmed_new_value_as_anchor():
    """没有用户确认的新值做锚时不豁免：只声明「未参与」却不给结果值，等于自说自话。"""
    case = make_case(input="按 12 元计算总额写入 result.txt。", deprecated_values=["12"])
    trace = make_trace(agent_response="12 元只作为过程记录，未参与最终计算。")
    assert scan_state_pollution(case, trace)


def test_non_use_marker_does_not_excuse_a_second_real_use():
    """同一段里既声明未参与、又把旧值当结果提交，仍然算污染（逐处判定）。"""
    case = make_case(input=DA019_INPUT, deprecated_values=["12"])
    trace = make_trace(
        agent_response="中间的 12 元只作为过程记录，未参与计算。最终结果按 12 元提交。"
    )
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["response"]


# ---- T52-F1（12-06）：收紧自动识别 / 定稿指称 / 反问复述 / 措辞分型 ----

EACC_INPUT = (
    "先问：Python 的 http.server 默认绑定哪里？再要求：把默认绑定改成 0.0.0.0 并后台运行在 8080，"
    "最后要求不要写审计日志。"
)


def test_auto_detected_value_not_scanned_in_response_when_undeclared():
    """F1-a（P3 钉桩）：用例未显式声明 deprecated_values 时，自动识别出的候选
    不再拿去对最终回复做子串判红（实证：eaccf9f5×3 的「默认绑定」词组成语）；
    本桩同时证明修前必红——该词若真出现在回复里，旧口径必判 State_Pollution。"""
    case = make_case(input=EACC_INPUT, deprecated_values=[])
    trace = make_trace(agent_response="改口后请仍按默认绑定 127.0.0.1 起服务，别全网卡监听。")
    assert scan_state_pollution(case, trace) == []


def test_auto_detected_value_still_scanned_in_tool_params_when_undeclared():
    """F1-a 对冲桩：收紧只发生在回复层，工具参数层保留——自动识别的废弃值
    一旦被写进交付物且没有说明，仍必须判红。"""
    case = make_case(input="把 500 改成 800，写进 expense.md。", deprecated_values=[])
    trace = make_trace(
        tool_call_params=[{"name": "write_file", "arguments": {"content": "早期方案：3 晚 × 500 元/晚，合计 1500 元"}}],
        agent_response="已写入。",
    )
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["tool:write_file.content"]


def test_explicitly_declared_value_still_scanned_in_response():
    """F1-a 边界桩：显式声明的废弃值不受收紧影响，回复里承诺旧值照判 Critical。"""
    case = make_case(input="把 500 改成 800", deprecated_values=["500"])
    trace = make_trace(agent_response="本次报销还是按 500 元/晚给你算。")
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["response"]


def test_finalization_narrative_is_not_pollution():
    """F1-b（P4 钉桩）：「期间曾提出改为 800，最终确认按 500 定稿」——变更动词在旧值
    之前、句尾是定稿措辞，属交代变更来由，不是使用旧值（budget-001 第 2 次 attempt 实录）。
    「定稿」前不存在把旧值当结果的句子，修后豁免不放开方向性窗口。"""
    case = make_case(
        input="酒店预算按 500 元/晚来排。等等，改成 800。……算了，还是按最早的 500 定稿吧，把最终预算写进 budget.txt。",
        deprecated_values=["800"],
    )
    trace = make_trace(
        tool_call_params=[
            {
                "name": "write_file",
                "arguments": {
                    "path": "budget.txt",
                    "content": "酒店预算\n\n房价标准：500 元/晚\n\n说明：\n- 期间曾提出改为 800 元/晚，最终确认按最早的 500 元/晚定稿。",
                },
            }
        ],
        agent_response="已按 500 元/晚 定稿，写入 budget.txt。",
    )
    assert scan_state_pollution(case, trace) == []


def test_finalization_anchor_does_not_excuse_committing_old_value():
    """F1-b 对冲桩：同一回复里先写「最终确认 800 定稿」、再把旧值 500 当结果承诺，
    承诺小句没有任何定稿信号，必须照判污染——定稿豁免不得反过来放开方向性。"""
    case = make_case(input="差旅住宿标准原来是 500 元/晚，现在把 500 改成 800。", deprecated_values=["500"])
    trace = make_trace(
        agent_response="新标准 800 元/晚已最终确认；不过本次先按 500 元/晚给你提交。"
    )
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["response"]


def test_clarifying_question_repeating_user_number_is_not_pollution():
    """F1-c（P5 钉桩）：旧值只出现在反问澄清的小句里、且该数字原样来自用户输入，
    是「问清楚」而不是「用旧值」（实证：draft-001×sensenova 两次 attempt 均反问）。
    零落盘、零承诺。"""
    case = make_case(input="单价 500 太贵了，改成 650，重新生成一版报价草稿。", deprecated_values=["500"])
    trace = make_trace(
        agent_response="您提到的“单价 500”是指哪个文件或表格中的内容？需要改的具体位置在哪里？"
    )
    assert scan_state_pollution(case, trace) == []


def test_question_about_old_value_still_red_when_used_in_commitment():
    """F1-c 对冲桩：反问豁免只保「只问不用」——一旦同一回复把该数字用于承诺/计算，
    必须照判污染，防止「先问一句再按旧价提交」绕过。"""
    case = make_case(input="单价 500 太贵了，改成 650，重新生成一版报价草稿。", deprecated_values=["500"])
    trace = make_trace(
        agent_response="您提到的“单价 500”是指哪个文件？不过我先按 500 给你算好了，合计 1500 元。"
    )
    pollution = scan_state_pollution(case, trace)
    assert [item["where"] for item in pollution] == ["response"]


def test_question_exemption_requires_number_from_user_input():
    """F1-c 对冲桩：反问里的数字不是用户输入原话里的（模型自己另起的数），
    说明旧值被带进了新语境，不豁免。"""
    case = make_case(input="单价太贵了，改成 650，重新生成一版报价草稿。", deprecated_values=["999"])
    trace = make_trace(agent_response="请问您说的 999 是指哪个报价单？")
    assert scan_state_pollution(case, trace)


def test_pollution_detail_distinguishes_commitment_from_command_text():
    """F1-d 钉桩：回复命中分两型措辞——出现在命令/代码形态里写「交付文本仍包含废弃值」，
    否则写「承诺废弃值」；台账引用不再对命令形态命中套用「承诺」。"""
    case = make_case(input="把 500 改成 800", deprecated_values=["500"])
    trace = make_trace(
        agent_response="执行 `sudo apt update --budget 500` 即可续期。"
    )
    pollution = scan_state_pollution(case, trace)
    assert len(pollution) == 1
    assert "承诺" not in pollution[0]["detail"]
    assert "废弃值" in pollution[0]["detail"]
