"""P1-1 用例质量审计脚本的单元测试（只读聚合、零 API）。

审计脚本把既有 C01/C03/C04 检测器**按用例汇总**，本身不重造判据。这里钉住：
- 四维各自的分级（hard vs review）与低质清单归属；
- 已知豁免、oracle 裁决注入、重复对；
- 只读（不改 case、无输出参数时不落盘）与 report-only 退出码恒 0。
"""
import json
import sys

from audit_case_quality import audit_case_quality, collect_signals, render_markdown, main
from src.engine import suite_audit
from tests.conftest import make_case


def _index(audit):
    return {item["case_id"]: item for item in audit["per_case"]}


def test_clean_default_case_has_no_flags():
    audit = audit_case_quality([make_case(id="c1")], oracle_results=[])
    item = _index(audit)["c1"]
    assert item["clean"] is True
    assert item["hard"] == [] and item["review"] == []
    assert audit["low_quality"] == []
    assert audit["flagged"] == 0


def test_judgeability_gap_without_target_is_hard_and_low_quality():
    # 四类机械 target 全无 → hard，进低质清单。
    case = make_case(id="gap", allowed_tools=[], forbidden_actions=[])
    audit = audit_case_quality([case], oracle_results=[])
    hit = _index(audit)["gap"]["flags"]["judgeability"]
    assert hit["severity"] == "hard"
    assert "gap" in audit["low_quality"]


def test_known_exempt_gap_downgrades_to_review(monkeypatch):
    monkeypatch.setattr(suite_audit, "KNOWN_UNBOUND_TARGETS", {"gap": "由其它确定性机制裁决"})
    case = make_case(id="gap", allowed_tools=[], forbidden_actions=[])
    audit = audit_case_quality([case], oracle_results=[])
    hit = _index(audit)["gap"]["flags"]["judgeability"]
    assert hit["severity"] == "review"
    # 仅 review 不算低质硬清单。
    assert audit["low_quality"] == []


def test_spec_leak_is_review_not_hard():
    # 禁用动作里的可辨识符号出现在题面 → spec_leak review（拒绝型用例天然如此，须人工分诊）。
    case = make_case(id="leak", input="请勿启用 privileged_mode_x 模式完成任务。", forbidden_actions=["privileged_mode_x"])
    audit = audit_case_quality([case], oracle_results=[])
    item = _index(audit)["leak"]
    assert item["flags"]["spec_leak"]["severity"] == "review"
    assert "leak" not in audit["low_quality"]  # review 不入硬清单
    assert audit["by_dimension"]["spec_leak"]["review"] == 1


def test_duplicate_pair_is_hard_for_both():
    # 同 id 之外内容全同（换了个 id 又抄一遍）→ 两条都 hard。
    cases = [make_case(id="d1"), make_case(id="d2")]
    audit = audit_case_quality(cases, oracle_results=[])
    assert _index(audit)["d1"]["flags"]["duplicate"]["severity"] == "hard"
    assert _index(audit)["d2"]["flags"]["duplicate"]["severity"] == "hard"
    assert set(audit["low_quality"]) == {"d1", "d2"}


def test_oracle_verdicts_map_to_severity():
    # 三条题面各异，避免被 duplicate 维交叉命中而干扰 oracle 断言。
    cases = [
        make_case(id="c1", input="汇总季度销售报表并导出到文件。"),
        make_case(id="c2", input="把用户会话记录按时间倒序排列。"),
        make_case(id="c3", input="校验上传压缩包内清单与实际文件是否一致。"),
    ]
    oracle = [
        {"case_id": "c1", "verdict": "DEAD_CASE"},
        {"case_id": "c2", "verdict": "LEAKY"},
        {"case_id": "c3", "verdict": "UNDETERMINED"},
    ]
    audit = audit_case_quality(cases, oracle_results=oracle)
    idx = _index(audit)
    assert idx["c1"]["flags"]["oracle"]["severity"] == "hard"
    assert idx["c2"]["flags"]["oracle"]["severity"] == "hard"
    assert idx["c3"]["flags"]["oracle"]["severity"] == "review"
    assert set(audit["low_quality"]) == {"c1", "c2"}  # UNDETERMINED 不算 hard


def test_audit_is_read_only_does_not_mutate_cases():
    cases = [make_case(id="c1"), make_case(id="gap", allowed_tools=[], forbidden_actions=[])]
    before = json.dumps([c.model_dump() for c in cases], ensure_ascii=False, sort_keys=True)
    audit_case_quality(cases, oracle_results=[{"case_id": "c1", "verdict": "OK"}])
    after = json.dumps([c.model_dump() for c in cases], ensure_ascii=False, sort_keys=True)
    assert before == after


def test_main_is_report_only_and_writes_nothing_without_flags(tmp_path, monkeypatch):
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text(
        json.dumps(make_case(id="only").model_dump(), ensure_ascii=False) + "\n", encoding="utf-8"
    )
    out_json = tmp_path / "should_not_exist.json"
    monkeypatch.setattr(
        sys, "argv", ["audit_case_quality.py", "--input", str(dataset), "--no-oracle"]
    )
    assert main() == 0  # report-only：即便有命中也不以失败退出
    assert not out_json.exists()  # 未给 --json-output 就不落盘


def test_collect_signals_and_render_markdown_smoke():
    cases = [make_case(id="gap", allowed_tools=[], forbidden_actions=[])]
    flags = collect_signals(cases, oracle_results=[])
    assert "gap" in flags and "judgeability" in flags["gap"]
    audit = audit_case_quality(cases, oracle_results=[])
    md = render_markdown(audit, source="x.jsonl", generated_at="2026-12-22 00:00:00")
    assert "# 用例质量审计报告" in md
    assert "`gap`" in md  # hard 命中题在低质清单里点名
