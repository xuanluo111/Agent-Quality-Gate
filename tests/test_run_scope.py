"""N6：批次 run-mode 语义标签与「子集视图不得当验收」声明。

边界：标签只是对样本口径的事实陈述，**不进 gate 判定链**——改它不会让任何用例
变红或变绿，也不新增数值阈值（AGENTS.md 纪律 1／6）。它防的是 06 §四 T49 那类
误读：18 条 smoke 视图跑出的通过率被当成模型结论对外引用。
"""

from src.engine.report import (
    RUN_SCOPE_LABELS,
    _render_run_scope_block,
    classify_run_scope,
    generate_markdown,
)

from tests.test_report import run_meta, sample_results, stats

CORPUS = "cases/core_suite.jsonl"


def make_summary(dataset=CORPUS, epoch_source="computed", population=271, sample_size=271):
    return {
        "dataset": dataset,
        "dataset_epoch_source": epoch_source,
        "population": population,
        "sample_size": sample_size,
    }


def test_full_corpus_is_acceptance_eligible():
    """跑满语料本体：判作 full-corpus，页眉不该喊狼（无告警）。"""
    scope = classify_run_scope(make_summary())
    assert scope["scope"] == "full-corpus"
    assert scope["acceptance_eligible"] is True
    assert scope["notes"] == []
    text = _render_run_scope_block({"run_scope": scope})
    assert "不得作为发布或验收依据" not in text
    assert "全量语料" in text


def test_declared_subset_view_is_blocked_from_acceptance():
    """子集视图（smoke 等）：复用钉代际时已有的 declared 信号，不得当验收依据。"""
    scope = classify_run_scope(make_summary(dataset="cases/smoke.jsonl", epoch_source="declared",
                                           population=18, sample_size=18))
    assert scope["scope"] == "subset-view"
    assert scope["acceptance_eligible"] is False
    text = _render_run_scope_block({"run_scope": scope})
    assert "⚠️ **本批不得作为发布或验收依据**" in text
    assert "smoke.jsonl" in text and "core_suite.jsonl" in text


def test_sampling_inside_corpus_is_not_full_corpus():
    """语料内抽样：分母没跑满，同样不给验收资格。"""
    scope = classify_run_scope(make_summary(population=271, sample_size=40))
    assert scope["scope"] == "sampled"
    assert scope["acceptance_eligible"] is False
    assert "40/271" in " ".join(scope["notes"])


def test_undeclared_non_corpus_dataset_needs_manual_check():
    """既不是语料本体、又没有视图声明（如 --dataset 自定义集）：不替它背书。"""
    scope = classify_run_scope(make_summary(dataset="cases/t43_capability_expansion.jsonl"))
    assert scope["scope"] == "custom-dataset"
    assert scope["acceptance_eligible"] is False
    assert "需人工确认" in " ".join(scope["notes"])


def test_view_and_sampling_report_both_notes():
    """视图 + 抽样同时成立：视图优先，但抽样那条也要露出来，不能只报一个原因。"""
    scope = classify_run_scope(make_summary(dataset="cases/smoke.jsonl", epoch_source="declared",
                                           population=271, sample_size=9))
    assert scope["scope"] == "subset-view"
    assert len(scope["notes"]) == 2


def test_empty_summary_from_old_run_does_not_crash():
    """历史 run 的 summary 没有这些字段：退回 custom-dataset，不猜、不炸。"""
    scope = classify_run_scope({})
    assert scope["scope"] == "custom-dataset"
    assert scope["acceptance_eligible"] is False
    assert _render_run_scope_block({})  # 未预置 run_scope 时自行判定


def test_report_header_and_summary_json_carry_the_label(tmp_path):
    """端到端：页眉第一屏可见，且 summary.json 里机器可读。"""
    # 现成 stats() 是 population=20 / sample_size=4 的抽样场景：即使数据集是语料本体，
    # 分母没跑满就不能拿“全量”资格。
    sampled_path = tmp_path / "sampled.md"
    sampled_summary = generate_markdown(sample_results(), str(sampled_path),
                                        run_meta=dict(run_meta(), dataset=CORPUS),
                                        stats=stats(), write_ledger=False)
    sampled_text = sampled_path.read_text(encoding="utf-8")
    assert sampled_summary["run_scope"]["scope"] == "sampled"
    assert "⚠️ **本批不得作为发布或验收依据**" in sampled_text

    # 把分母对齐成跑满全集，才应该翻成无告警的 full-corpus
    full = dict(stats(), population=271, sample_size=271)
    report_path = tmp_path / "report.md"
    summary = generate_markdown(sample_results(), str(report_path),
                                run_meta=dict(run_meta(), dataset=CORPUS),
                                stats=full, write_ledger=False)
    text = report_path.read_text(encoding="utf-8")
    assert "**批次口径**" in text
    assert summary["run_scope"]["scope"] == "full-corpus"
    assert "不得作为发布或验收依据" not in text

    # 同一批改成带视图声明的跑法，页眉必须翻成"不得当验收"
    view_path = tmp_path / "view.md"
    view_summary = generate_markdown(sample_results(), str(view_path),
                                     run_meta=dict(run_meta(), dataset=CORPUS),
                                     stats=full, write_ledger=False,
                                     epoch_override="06cdcd5b48467706")
    view_text = view_path.read_text(encoding="utf-8")
    assert view_summary["dataset_epoch_source"] == "declared"
    assert view_summary["run_scope"]["scope"] == "subset-view"
    assert "⚠️ **本批不得作为发布或验收依据**" in view_text


def test_every_scope_has_a_display_label():
    """四态都要有中文标签，否则页眉会漏出英文枚举。"""
    assert set(RUN_SCOPE_LABELS) == {"full-corpus", "subset-view", "sampled", "custom-dataset"}
