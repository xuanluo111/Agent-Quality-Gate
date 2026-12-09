"""交付物引用路径核验的单测：抽取边界、两类失效的区分、豁免必须有理由。

纪律来源：含业务逻辑的模块必须配套单测（CONTRIBUTING「提交前检查」）。
覆盖口径（都是本轮实测踩到或刻意设计的点）：
- `{json,md}` 是**枚举**不是通配，必须展开；真通配与 `<占位符>` 要整条跳过而不是截断——
  截断成 `reports/runs/` 会让它溜过拦截、把跳过伪装成核过；
- 中文文件名不得被 ASCII 字符集截断（本仓库交付物大量中文名，截断即整批假红）；
- `missing`（死链）不接受任何豁免，`untracked` 必须写明理由才放行；
- 豁免清单缺失 → 空集（新退化判红），存在但 JSON 坏 → 抛错，不许静默失权；
- 自检步必须真被 main() 的 steps 引用，否则等于一条永远不跑的自检。
"""
import json

import pytest

from src.engine.deliverable_lint import (
    Exemptions,
    KIND_IGNORED,
    KIND_MISSING,
    KIND_UNTRACKED,
    check_ref,
    expand_braces,
    extract_refs,
    filter_ignored,
    lint_docs,
    lint_document,
    load_exemptions,
)

# ---------------------------------------------------------------------------
# 抽取：路径边界
# ---------------------------------------------------------------------------


def test_brace_enumeration_is_expanded_not_dropped():
    got = list(extract_refs("见 `reports/b1/summary.{json,md}` 两份"))
    assert got == ["reports/b1/summary.json", "reports/b1/summary.md"]


def test_wildcards_and_placeholders_are_skipped_not_truncated():
    """占位符若被在 `<` 处截断，剩下的 `reports/runs/` 会当成真路径去判定。"""
    assert list(extract_refs("`reports/runs/*/summary.json`")) == []
    assert list(extract_refs("`reports/runs/<run_id>/results.jsonl`")) == []
    assert list(extract_refs("模板 `{{ run_id }}` 形态")) == []


def test_path_inside_command_span_is_extracted():
    assert list(extract_refs("跑 `.venv/bin/python scripts/pack_originality.py --dry`")) == [
        "scripts/pack_originality.py"
    ]


def test_cjk_file_name_is_not_truncated():
    """本仓库交付物多为中文名：截断成 `…/06-` 会把好指针报成死链。"""
    assert list(extract_refs("`docs/priority-2026q4/06-统一待做与排期-2619.md §六`")) == [
        "docs/priority-2026q4/06-统一待做与排期-2619.md"
    ]
    assert list(extract_refs("`deliverables/aqg-2611/01-评测报告.md`）")) == [
        "deliverables/aqg-2611/01-评测报告.md"
    ]


def test_anchor_and_lineno_are_stripped():
    assert list(extract_refs("见 `src/engine/gate.py:120`")) == ["src/engine/gate.py"]
    assert list(extract_refs("见 `docs/x.md#section`")) == ["docs/x.md"]


def test_non_allowlisted_root_is_not_treated_as_path():
    """README.md、node_modules/ 之类不在仓库一手件白名单里，不参与判定。"""
    assert list(extract_refs("见 `README.md` 与 `node_modules/x.js`")) == []


def test_expand_braces_without_braces_is_passthrough():
    assert expand_braces("cases/a.json") == ["cases/a.json"]
    assert expand_braces("a/summary.{json,md}") == ["a/summary.json", "a/summary.md"]


# ---------------------------------------------------------------------------
# 豁免清单：缺失与损坏都不能静默失权
# ---------------------------------------------------------------------------


def test_missing_exemption_file_yields_empty_set(tmp_path):
    ex = load_exemptions(tmp_path / "nope.json")
    assert ex.covers_ref("reports/risk_ledger.json") is False
    assert ex.covers_file("deliverables/x/01.md") is False


def test_corrupt_exemption_json_raises_not_silently_untrusted(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        load_exemptions(bad)


# ---------------------------------------------------------------------------
# 判定：两类失效必须可区分
# ---------------------------------------------------------------------------


def _tree(tmp_path):
    (tmp_path / "reports").mkdir(parents=True)
    (tmp_path / "reports" / "real.json").write_text("{}", encoding="utf-8")
    (tmp_path / "reports" / "local_only.json").write_text("{}", encoding="utf-8")
    (tmp_path / "reports" / "empty_dir").mkdir()
    (tmp_path / "reports" / "kept").mkdir()
    (tmp_path / "reports" / "kept" / "one.md").write_text("x", encoding="utf-8")


def test_check_ref_distinguishes_missing_untracked_and_tracked(tmp_path):
    _tree(tmp_path)
    tracked = {"reports/real.json", "reports/kept/one.md"}
    assert check_ref("reports/real.json", tmp_path, tracked) is None
    assert check_ref("reports/local_only.json", tmp_path, tracked) == KIND_UNTRACKED
    assert check_ref("reports/gone.json", tmp_path, tracked) == KIND_MISSING


def test_directory_needs_tracked_descendant(tmp_path):
    """目录本身不进 ls-files：判它「能否随克隆得到」要看有没有已跟踪的后代。"""
    _tree(tmp_path)
    tracked = {"reports/kept/one.md"}
    assert check_ref("reports/kept/", tmp_path, tracked) is None
    assert check_ref("reports/empty_dir/", tmp_path, tracked) == KIND_UNTRACKED


# ---------------------------------------------------------------------------
# ignored 类：同一份正文不得随机器漂移（12-09 在干净克隆里实测抓到的缺陷）
# ---------------------------------------------------------------------------


def test_check_ref_without_ignore_info_stays_on_the_strict_side(tmp_path):
    """没拿到 ignore 信息时，「本机不存在」一律当死链——不拿「说不清」当放行理由。"""
    _tree(tmp_path)
    assert check_ref("reports/never_written.json", tmp_path, set()) == KIND_MISSING


def test_ignored_artifact_and_untracked_one_share_the_same_fate(tmp_path):
    """作者机上存在→untracked，克隆里不存在但被 ignore→ignored：
    两者都只能靠**同一条已登记理由**放行——这才叫结论不随机器变。"""
    _tree(tmp_path)
    tracked = {"reports/real.json"}
    doc = "deliverables/d/01.md"
    _doc(tmp_path, doc, "台账 `reports/ledger.json`")
    ex = Exemptions(ref={"reports/ledger.json": {"reason": "每机派生件"}}, scope={})

    # 作者机一侧：文件在盘上但未入库
    (tmp_path / "reports" / "ledger.json").write_text("{}", encoding="utf-8")
    author = lint_document(doc, tmp_path, tracked, ex)
    assert author["findings"] == [] and author["exempted"] == ["reports/ledger.json"]

    # 克隆一侧：文件不存在，但 git 说它被 .gitignore 规则排除
    (tmp_path / "reports" / "ledger.json").unlink()
    clone = lint_document(doc, tmp_path, tracked, ex, ignored={"reports/ledger.json"})
    assert clone["findings"] == [] and clone["exempted"] == ["reports/ledger.json"]

    # 而没有登记理由时，两侧都必须红（新三类不是新开后门）
    naked = Exemptions(ref={}, scope={})
    assert [
        f.kind
        for f in lint_document(doc, tmp_path, tracked, naked, ignored={"reports/ledger.json"})["findings"]
    ] == [KIND_IGNORED]


def test_filter_ignored_short_circuits_without_git(tmp_path):
    """没有候选就不去动 git——否则无 .git 的环境会被本步多一个不必要的失败源。"""
    assert filter_ignored(tmp_path, []) == set()


def test_filter_ignored_only_returns_the_ignored_subset(tmp_path):
    """真 git 仓（造在 tmp_path 里）：只回被规则命中的那批，重复入参不去重失败。"""
    import subprocess

    (tmp_path / ".gitignore").write_text("derived.json\n", encoding="utf-8")
    assert subprocess.run(["git", "-C", str(tmp_path), "init", "-q"]).returncode == 0
    got = filter_ignored(tmp_path, ["derived.json", "plain.json", "derived.json"])
    assert got == {"derived.json"}


def test_filter_ignored_fails_closed_when_git_cannot_answer(tmp_path):
    """不在 git 仓里时 rc=128：必须抛错，不能退化成「全没被忽略」把派生件误判成死链。"""
    with pytest.raises(RuntimeError, match="git check-ignore 失败"):
        filter_ignored(tmp_path, ["whatever.json"])


def test_lint_docs_with_injected_tracked_does_not_ask_git(tmp_path):
    """单测注入 tracked 时也不得去跑 git：判定链必须可离线重现。"""
    _tree(tmp_path)
    _doc(tmp_path, "deliverables/d/01.md", "见 `reports/gone.json`")
    out = tmp_path / "deliverables" / "d" / "01.md"
    summary = lint_docs(
        tmp_path, [out], Exemptions(ref={"reports/gone.json": {"reason": "x"}}, scope={}),
        tracked=set(),
    )
    # 没问 git → gone.json 不在 ignored 集里 → 仍是不可豁免的死链
    assert [f.kind for f in summary["findings"]] == [KIND_MISSING]


# ---------------------------------------------------------------------------
# 整篇 / 整目录豁免
# ---------------------------------------------------------------------------


def _doc(tmp_path, rel, text):
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_dead_link_cannot_be_exempted(tmp_path):
    """写错的路径就是写错：登记豁免也救不了，只能改正文。"""
    _tree(tmp_path)
    _doc(tmp_path, "deliverables/d/01.md", "一手件在 `reports/gone.json`")
    ex = Exemptions(ref={"reports/gone.json": {"reason": "随便写的理由"}}, scope={})
    out = lint_document("deliverables/d/01.md", tmp_path, {"reports/real.json"}, ex)
    assert [f.kind for f in out["findings"]] == [KIND_MISSING]
    assert out["exempted"] == []


def test_untracked_ref_needs_reason_to_pass(tmp_path):
    _tree(tmp_path)
    _doc(tmp_path, "deliverables/d/01.md", "台账本体 `reports/local_only.json`")
    tracked = {"reports/real.json"}
    doc = "deliverables/d/01.md"

    no_reason = lint_document(doc, tmp_path, tracked, Exemptions(ref={"reports/local_only.json": {}}, scope={}))
    assert [f.kind for f in no_reason["findings"]] == [KIND_UNTRACKED]

    with_reason = lint_document(
        doc, tmp_path, tracked, Exemptions(ref={"reports/local_only.json": {"reason": "每机派生件"}}, scope={})
    )
    assert with_reason["findings"] == []
    assert with_reason["exempted"] == ["reports/local_only.json"]


def test_ref_exemption_does_not_leak_to_sibling(tmp_path):
    """放行按**全等路径**算，不是前缀：已登记的台账本体不得顺手放行它的备份件。"""
    _tree(tmp_path)
    (tmp_path / "reports" / "local_only.json.bak").write_text("{}", encoding="utf-8")
    _doc(
        tmp_path,
        "deliverables/d/01.md",
        "本体 `reports/local_only.json` 与备份 `reports/local_only.json.bak`",
    )
    ex = Exemptions(ref={"reports/local_only.json": {"reason": "每机派生件"}}, scope={})
    out = lint_document("deliverables/d/01.md", tmp_path, set(), ex)
    assert out["exempted"] == ["reports/local_only.json"]
    assert [f.ref for f in out["findings"]] == ["reports/local_only.json.bak"]


def test_scope_exemption_skips_scan_but_still_reports_refs(tmp_path):
    """外发包说明按包根计基准：整篇不判，但抽到的条数要回报，不能装作没看见。"""
    _tree(tmp_path)
    _doc(tmp_path, "deliverables/pkg/00.md", "排除 `workspace/` 与 `reports/local_only.json`")
    ex = Exemptions(ref={}, scope={"deliverables/pkg": {"reason": "路径基准是包根"}})
    out = lint_document("deliverables/pkg/00.md", tmp_path, set(), ex)
    assert out["scoped"] is True
    assert out["findings"] == []
    assert "reports/local_only.json" in out["refs"]


def test_scope_entry_without_reason_is_not_applied(tmp_path):
    _tree(tmp_path)
    _doc(tmp_path, "deliverables/pkg/00.md", "排除 `reports/local_only.json`")
    out = lint_document("deliverables/pkg/00.md", tmp_path, set(), Exemptions(ref={}, scope={"deliverables/pkg": {}}))
    assert [f.kind for f in out["findings"]] == [KIND_UNTRACKED]


def test_lint_docs_counts_files_and_refs_with_generator_input(tmp_path):
    """传生成器时不得把 docs 消耗掉再算长度（曾把 files 记成 0）。"""
    _tree(tmp_path)
    _doc(tmp_path, "deliverables/d/01.md", "见 `reports/real.json`")
    _doc(tmp_path, "deliverables/d/02.md", "见 `reports/real.json` 与 `reports/gone.json`")
    docs = iter(sorted((tmp_path / "deliverables").glob("*/*.md")))
    summary = lint_docs(
        tmp_path, docs, Exemptions(ref={}, scope={}), tracked={"reports/real.json"}
    )
    assert summary["files"] == 2
    assert summary["refs"] == 3  # real 两份各计一次 + gone 一份
    assert [f.ref for f in summary["findings"]] == ["reports/gone.json"]


def test_lint_docs_without_injection_still_needs_git(tmp_path):
    """生产侧不传 tracked 时必须真去取集合；取不到就抛错，不得退化成「全部可得」。"""
    _doc(tmp_path, "deliverables/d/01.md", "见 `reports/real.json`")
    with pytest.raises(RuntimeError, match="git ls-files 失败"):
        lint_docs(tmp_path, sorted((tmp_path / "deliverables").glob("*/*.md")), Exemptions(ref={}, scope={}))


# ---------------------------------------------------------------------------
# 接线与真仓
# ---------------------------------------------------------------------------


def test_step_is_registered_in_offline_layer():
    """写出来但没进 main() 的 steps，等于一条永远不跑的自检。"""
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_deliverable_refs()" in block


def test_real_repo_deliverables_pass_this_gate():
    """真仓实测：四组交付物的指针必须全部兑现（死链 0、未入库项全部已登记理由）。

    前提同身份自检：本目录要在 git 工作树内，否则无法界定「已跟踪」集合。
    """
    import subprocess

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内（源码包/归档形态）：无法界定已跟踪文件集合")

    step = verify.step_deliverable_refs()

    assert step.ok is True, step.detail
    assert "死链 0" in step.detail
