"""N5：判定链盲区与不可判定存量披露节。

边界：本节只把 summary 已有字段（non_capability_samples / unknown_count /
untrusted_samples / 可选 oracle_selfcheck）合并成"本轮看不到什么"的陈述，
**不进 gate 判定链、不做文件 IO、不新增数值阈值**（AGENTS.md 纪律 1／6）。
它防的是"undetermined 存量被静默吞掉"——读者只盯通过率，不知道有一批样本
本轮根本没下结论。数据集→控制项映射盲区、分层通过率分别由既有节承载，本节
不重复，只互补。
"""

from src.engine.report import _render_criteria_blind_spot_block, generate_markdown

from tests.test_report import run_meta, sample_results, stats

CORPUS = "cases/core_suite.jsonl"


def make_summary(total=271, non_cap=30, unknown=12, untrusted=20,
                 measurable=271, oracle=None):
    s = {
        "total_cases": total,
        "non_capability_samples": non_cap,
        "unknown_count": unknown,
        "untrusted_samples": untrusted,
        "measurable_cases": measurable,
    }
    if oracle is not None:
        s["oracle_selfcheck"] = oracle
    return s


def test_zero_total_renders_nothing():
    """空批次不印空节，避免历史空 run 造出一张误导性表格。"""
    assert _render_criteria_blind_spot_block({"total_cases": 0}) == ""
    assert _render_criteria_blind_spot_block({}) == ""


def test_undetermined_stock_and_percentage():
    """undetermined 存量 = non_capability/total，比例须能人工复算。"""
    text = _render_criteria_blind_spot_block(make_summary(total=200, non_cap=40))
    assert "判定链盲区与不可判定存量（N5）" in text
    assert "`40/200` 条 = `20.00%`" in text
    assert "既不算通过也不算失败" in text


def test_breakdown_lists_unknown_and_untrusted():
    """细分要同时点名 unknown 与 untrusted，让读者看到构成。"""
    text = _render_criteria_blind_spot_block(make_summary(unknown=7, untrusted=15))
    assert "`failure_class=unknown` 7 条" in text
    assert "门禁不可信标记 15 条" in text


def test_oracle_mounted_reports_static_debt():
    """挂载 oracle 快照时，报出语料里的静态 undetermined 欠债。"""
    text = _render_criteria_blind_spot_block(
        make_summary(oracle={"undetermined_cases_count": 261, "total_cases": 271})
    )
    assert "C01 静态判据欠债" in text
    assert "语料 271 条中 261 条" in text
    assert "非本轮模型问题" in text


def test_oracle_not_mounted_says_so_without_io():
    """未挂载 oracle 字段时明说未挂载，且绝不自己读文件（零 IO 口径）。"""
    text = _render_criteria_blind_spot_block(make_summary())
    assert "未挂载" in text
    assert "oracle_selfcheck" in text
    # 两个分支必须共享同一标头，读者扫「C01」无论挂载与否都能定位
    assert "C01 静态判据欠债" in text


def test_scoped_against_coverage_and_dimension_sections():
    """必须显式划清与 ISACA 控制覆盖、维度分层两节的边界，防双计误读。"""
    text = _render_criteria_blind_spot_block(make_summary())
    assert "ISACA 控制覆盖" in text
    assert "维度分层" in text
    assert "不重复制表" in text


def test_zero_non_capability_still_discloses_zero():
    """全可判时也要说清存量=0，不能整段消失让人以为漏渲染。"""
    text = _render_criteria_blind_spot_block(make_summary(non_cap=0))
    assert "`0/271` 条 = `0.00%`" in text


def test_report_end_to_end_carries_blind_spot_section(tmp_path):
    """真实走一遍 generate_markdown：节应落进成品 md，数字与 summary 对齐。"""
    report_path = tmp_path / "report.md"
    summary = generate_markdown(sample_results(), str(report_path),
                                run_meta=dict(run_meta(), dataset=CORPUS),
                                stats=stats(), write_ledger=False)
    text = report_path.read_text(encoding="utf-8")
    assert "判定链盲区与不可判定存量（N5）" in text
    non_cap = summary["non_capability_samples"]
    total = summary["total_cases"]
    assert f"`{non_cap}/{total}` 条" in text


def test_oracle_weak_assertion_probe_surfaces_without_blocking():
    """D13-15 弱断言探针挂载时只报告：显式写正交、不改门禁/退出码。"""
    text = _render_criteria_blind_spot_block(
        make_summary(oracle={"undetermined_cases_count": 261, "total_cases": 271, "weak_case_count": 212})
    )
    assert "C01 弱断言探针（D13-15，只报告）" in text
    assert "271 条中 212 条断言面偏弱" in text
    assert "不改门禁、退出码或通过率" in text

    # 未挂 weak 计数时不造句子（不臆造）
    plain = _render_criteria_blind_spot_block(
        make_summary(oracle={"undetermined_cases_count": 261, "total_cases": 271})
    )
    assert "弱断言探针" not in plain
