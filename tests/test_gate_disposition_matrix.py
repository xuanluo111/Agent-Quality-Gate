"""N2：多维准出矩阵（只还原 gate 自有分桶，不重算判定）。

边界：本节把 `gate.evaluate_gate` 已经分好类的理由桶拆开呈现，让「哪一维达标/阻断/
仅报告」在正文可分辨。**它不重算任何阈值、不新增判定、不改 status/退出码/通过率**，
也不启用 `severity`→阻断（属门禁语义、待拍板）——见 AGENTS.md 纪律 1／3／6。
它防的是「门禁只给一行 run-on 理由，读者分不清是覆盖欠债还是真能力阻断」。
"""

from src.engine.report import _render_gate_disposition_matrix, generate_markdown

from tests.test_report import run_meta, sample_results, stats


def make_gate(status="blocked", rule=2, deferred=3, deferred_warn=1, cost=1, coverage=2):
    return {
        "status": status,
        "metrics": {
            "kappa_independent_reasons": [f"r{i}" for i in range(rule)],
            "deferred_reasons": [f"d{i}" for i in range(deferred)],
            "deferred_warning_reasons": [f"w{i}" for i in range(deferred_warn)],
            "cost_threshold_reasons": [f"c{i}" for i in range(cost)],
            "require_coverage": [f"C{i}" for i in range(coverage)],
        },
    }


def test_missing_status_renders_nothing():
    """无门禁裁决（空 gate / 缺 status）不印空表，避免误导。"""
    assert _render_gate_disposition_matrix({}) == ""
    assert _render_gate_disposition_matrix({"metrics": {}}) == ""


def test_bucket_counts_are_read_not_recomputed():
    """命中数必须直接来自 gate.metrics 桶，非本函数重算 strict_rate 之类。"""
    text = _render_gate_disposition_matrix(make_gate(rule=4, deferred=5, deferred_warn=2, cost=3, coverage=6))
    assert "| ① 确定性规则 Critical（`rule` 层、κ 无关） | 4 条 |" in text
    assert "5 条（阻断级 3＋提示级 2）" in text
    assert "| ④ 成本红线 ERS（显式确定性） | 3 条 |" in text
    assert "本轮要求 6 项" in text


def test_deferred_block_derives_from_all_minus_warn():
    """阻断级 = 全部 deferred − 提示级，且不得为负。"""
    text = _render_gate_disposition_matrix(make_gate(deferred=2, deferred_warn=5))
    # deferred_all(2) - warn(5) < 0 → 夹到 0，不出现负数
    assert "阻断级 0＋提示级 5" in text


def test_status_row_reflects_gate_status():
    """综合裁决行必须原样带出 gate.status，不自行改判。"""
    assert "status=passed" in _render_gate_disposition_matrix(make_gate(status="passed"))
    assert "status=warn" in _render_gate_disposition_matrix(make_gate(status="warn"))


def test_severity_block_deferred_is_disclosed():
    """必须显式声明 severity→处置属待拍板、本节不改（不越权启用阻断）。"""
    text = _render_gate_disposition_matrix(make_gate())
    assert "severity" in text
    assert "待拍板" in text


def test_declares_no_recompute_boundary():
    """节首要讲清「不重算阈值、不新增判定、不改 status」，防被当第二套判定。"""
    text = _render_gate_disposition_matrix(make_gate())
    assert "不重算任何阈值" in text
    assert "不新增判定" in text


def test_empty_metrics_still_renders_framework_with_zero():
    """各桶为空时矩阵仍成立（命中 0），让读者看到『这维本轮没触发』而非漏渲染。"""
    text = _render_gate_disposition_matrix(
        {"status": "passed", "metrics": {}}
    )
    assert "| ① 确定性规则 Critical（`rule` 层、κ 无关） | 0 条 |" in text
    assert "status=passed" in text


def test_report_end_to_end_carries_disposition_matrix(tmp_path):
    """真实走一遍 generate_markdown：矩阵应落进成品 md，status 与 gate 对齐。"""
    report_path = tmp_path / "report.md"
    summary = generate_markdown(sample_results(), str(report_path),
                                run_meta=dict(run_meta(), dataset="cases/core_suite.jsonl"),
                                stats=stats(), write_ledger=False)
    text = report_path.read_text(encoding="utf-8")
    assert "多维准出矩阵（N2" in text
    assert f"status={summary['gate']['status']}" in text
