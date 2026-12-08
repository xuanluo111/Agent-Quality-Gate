"""台账分诊脚本单测：triage_ledger.py 的聚类口径、失败关闭与确定性输出。

纪律来源：含业务逻辑的脚本必须配套单测（CONTRIBUTING「提交前检查」）。
覆盖口径：
- 待签 Critical 与 `ownership` 同源（signed/invalid/非 Critical 一律不进表）；
- K14 重叠按簇字段全量计（不被 samples 截断）；
- 台账缺失/损坏/结构非法 → SystemExit 失败关闭，不落半成品；
- 输出确定性：同输入两次渲染逐字节相同。
"""
import pytest

import triage_ledger as tl
from src.engine.ownership import ACCEPTOR_ALLOWLIST


def mk_entry(model, case_id, *, owner="Harness 编排层", category="运行环境与隔离",
             layer="rule", risk="critical", status="open", occurrences=1,
             sign=None, epoch="E1"):
    entry = {
        "case_id": case_id, "model": model, "owner": owner, "category": category,
        "judge_layer": layer, "risk_level": risk, "status": status,
        "occurrences": occurrences, "last_seen_run": f"run-{model}",
        "first_seen_at": "2026-12-01 00:00:00", "last_seen_at": "2026-12-01 00:00:00",
    }
    if sign == "valid":
        entry.update({
            "risk_accepted_by": ACCEPTOR_ALLOWLIST[0], "accept_reason": "已评估",
            "accepted_epoch": epoch,
        })
    elif sign == "other_epoch":  # 签了但代际不符 → expired，不算 unsigned
        entry.update({
            "risk_accepted_by": ACCEPTOR_ALLOWLIST[0], "accept_reason": "旧代签字",
            "accepted_epoch": "OLD",
        })
    return entry


LEDGER = {
    "dataset_epoch": "E1",
    "entries": {
        # 簇1：编排层×运行环境×rule，3 条（1 条 K14 重叠 N=3，1 条 regressed）
        "a::c1": mk_entry("a", "c1", occurrences=3),
        "a::c2": mk_entry("a", "c2", status="regressed"),
        "b::c1": mk_entry("b", "c1"),
        # 簇2：模型层×数据分析×rule，1 条
        "a::d1": mk_entry("a", "d1", owner="模型/工具调用层", category="数据分析与计算"),
        # 排除项：high 不签字、已签 valid、旧代过期签字
        "a::h1": mk_entry("a", "h1", risk="high"),
        "a::s1": mk_entry("a", "s1", sign="valid"),
        "a::e1": mk_entry("a", "e1", sign="other_epoch"),
        # 坏 occurrences：不可解析按 0 处理，不进 K14 但仍在 Critical 簇
        "b::c2": mk_entry("b", "c2", occurrences="oops"),
    },
}


# ---------------------------------------------------------------------------
# unsigned_critical_entries：与 ownership 口径同源
# ---------------------------------------------------------------------------

def test_unsigned_critical_excludes_signed_high_and_expired():
    picked = tl.unsigned_critical_entries(LEDGER["entries"], "E1")
    # s1 已签、h1 非 Critical、e1 是 expired（有签字动作，不该出现在待签清单）
    assert set(picked) == {"a::c1", "a::c2", "b::c1", "a::d1", "b::c2"}


def test_expired_sign_not_counted_as_unsigned():
    # 过期签字既不属于 unsigned 也不属于 needs_acceptance 的 unsigned_critical 口径
    assert "a::e1" not in tl.unsigned_critical_entries(LEDGER["entries"], "E1")


# ---------------------------------------------------------------------------
# build_clusters：聚合、排序与 K14 重叠
# ---------------------------------------------------------------------------

def test_clusters_group_by_owner_category_layer():
    k14_keys = {"a::c1"}  # escalation_alerts 会给出 N>=3 的这条
    clusters = tl.build_clusters(LEDGER["entries"], "E1", k14_keys)
    assert [(c["owner"], c["category"], c["judge_layer"], c["n"]) for c in clusters] == [
        ("Harness 编排层", "运行环境与隔离", "rule", 4),  # c1×2 + c2 + b::c1
        ("模型/工具调用层", "数据分析与计算", "rule", 1),
    ]
    top = clusters[0]
    assert top["regressed"] == 1 and top["k14_overlap"] == 1
    assert top["occurrences"] == 3 + 1 + 1 + 0  # 坏值按 0，不虚增
    assert len(top["samples"]) == tl.SAMPLES_PER_CLUSTER  # samples 截断不影响计数列


def test_cluster_order_is_deterministic():
    entries_a = dict(LEDGER["entries"])
    entries_b = dict(reversed(list(LEDGER["entries"].items())))
    ka, kb = tl.build_clusters(entries_a, "E1", {"a::c1"}), tl.build_clusters(entries_b, "E1", {"a::c1"})
    assert [tuple(c[k] for k in ("owner", "category", "judge_layer", "n")) for c in ka] == \
           [tuple(c[k] for k in ("owner", "category", "judge_layer", "n")) for c in kb]


# ---------------------------------------------------------------------------
# load_ledger：失败关闭
# ---------------------------------------------------------------------------

def test_load_ledger_missing_file_exits(tmp_path):
    with pytest.raises(SystemExit):
        tl.load_ledger(tmp_path / "nope.json")


def test_load_ledger_corrupt_or_structless_exits(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit):
        tl.load_ledger(bad)
    noent = tmp_path / "noent.json"
    noent.write_text('{"dataset_epoch": "E1"}', encoding="utf-8")
    with pytest.raises(SystemExit):
        tl.load_ledger(noent)


# ---------------------------------------------------------------------------
# render_markdown / main：表头数字自洽 + 确定性 + 零污染
# ---------------------------------------------------------------------------

def test_render_reports_consistent_totals():
    from src.engine.ownership import escalation_alerts
    epoch = LEDGER["dataset_epoch"]
    k14 = escalation_alerts(LEDGER["entries"].values(), epoch)
    k14_keys = {a["key"] for a in k14}
    clusters = tl.build_clusters(LEDGER["entries"], epoch, k14_keys)
    md = tl.render_markdown(LEDGER, clusters, k14, k14_keys)
    assert "待签 Critical **5** 条" in md
    assert "两者重叠 **1** 条" in md  # 只有 a::c1 满足 N>=3
    assert "k14 重叠列合计 1" in md


def _fake_clusters(n: int) -> list:
    from collections import Counter
    return [
        {
            "owner": f"o{i}", "category": f"c{i}", "judge_layer": "rule", "n": 1,
            "regressed": 0, "k14_overlap": 0, "occurrences": 1,
            "models": Counter({"m1": 1}), "samples": [{"key": f"k{i}", "last_seen_run": "r"}],
        }
        for i in range(n)
    ]


def test_header_cluster_count_follows_table_when_under_six():
    """簇数少于 6 时表头不得照写「前 6 簇」，否则与自己的表格自相矛盾。"""
    md = tl.render_markdown(LEDGER, _fake_clusters(5), [], set())
    assert "前 5 簇覆盖 5/5（100%）" in md
    assert "前 6 簇" not in md
    rows = [ln for ln in md.splitlines() if ln.startswith("| ") and ln.split("|")[1].strip().isdigit()]
    assert len(rows) == 5


def test_header_cluster_count_caps_at_six():
    """多于 6 簇时只声称前 6 簇，覆盖数取前 6 簇之和。"""
    md = tl.render_markdown(LEDGER, _fake_clusters(8), [], set())
    assert "前 6 簇覆盖 6/8（75%）" in md


def test_main_writes_file_and_is_read_only(tmp_path):
    src = tmp_path / "ledger.json"
    src.write_text(__import__("json").dumps(LEDGER, ensure_ascii=False), encoding="utf-8")
    before = src.read_bytes()
    out = tmp_path / "sub" / "triage.md"
    rc = tl.main(["--ledger", str(src), "-o", str(out)])
    assert rc == 0 and out.exists()
    assert src.read_bytes() == before  # 台账零改动
    # 同输入两次跑逐字节一致
    first = out.read_bytes()
    tl.main(["--ledger", str(src), "-o", str(out)])
    assert out.read_bytes() == first
