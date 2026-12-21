"""P0-4 撤回与回滚演练脚本的单元测试（只读、零模型、不改状态）。

重点钉「分级正确 + 模拟恢复差异 + 只读 + 编号确定性」，全部走受控 tmp 树，不依赖真实备份：
- restorable / partial（缺 results.jsonl）/ corrupt（非法 JSON）三态一一对号；
- live 在场且结论不同 → 列出 reverts；live 不在场 → live_run_absent，revert 不算、不臆造一致；
- 备份有而 live 没有的用例归 only_in_backup；
- drill_id 确定性（同输入同 id，状态/差异变则变）；
- 演练绝不改动任何备份或 live 文件字节（只读底线）。
"""
import json
from pathlib import Path

from drill_rollback import (
    STATUS_CORRUPT,
    STATUS_PARTIAL,
    STATUS_RESTOREABLE,
    _drill_id,
    _load_verdicts,
    build_drill,
    drill_run_dir,
    drill_stamp,
    render_markdown,
    run_drill,
)


def _result_line(case_id, passed=True, strict=True, fail_reason=""):
    return json.dumps(
        {"result": {"case_id": case_id, "passed": passed, "strict_passed": strict, "fail_reason": fail_reason}},
        ensure_ascii=False,
    )


def _make_backup(tmp: Path, stamp: str, run: str, lines, *, ledger=True):
    root = tmp / ".rejudge_backup" / stamp
    (root / run).mkdir(parents=True, exist_ok=True)
    (root / run / "results.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / run / "summary.json").write_text(json.dumps({"run_id": run}), encoding="utf-8")
    (root / run / "report.md").write_text("# report", encoding="utf-8")
    if ledger:
        (root / "risk_ledger.json").write_text(json.dumps({"entries": {}}), encoding="utf-8")
    return root


def _make_live(tmp: Path, run: str, lines):
    live = tmp / "runs" / run
    live.mkdir(parents=True, exist_ok=True)
    (live / "results.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return live


def test_restorable_when_live_absent_no_revert(tmp_path):
    root = _make_backup(tmp_path, "20260101-000000", "runA", [_result_line("c1"), _result_line("c2")])
    info = drill_run_dir(root / "runA", tmp_path / "runs")
    assert info["status"] == STATUS_RESTOREABLE
    assert info["live_run_present"] is False
    assert info["revert_count"] == 0  # live 不在盘 → 不臆造差异，也不冒充一致


def test_live_present_computes_reverts(tmp_path):
    root = _make_backup(tmp_path, "20260101-000000", "runA", [_result_line("c1", passed=False, fail_reason="X")])
    _make_live(tmp_path, "runA", [_result_line("c1", passed=True)])
    info = drill_run_dir(root / "runA", tmp_path / "runs")
    assert info["status"] == STATUS_RESTOREABLE
    assert info["live_run_present"] is True
    assert info["revert_count"] == 1
    rv = info["reverts"][0]
    assert rv["case_id"] == "c1"
    assert rv["live"]["passed"] is True and rv["restored_to"]["passed"] is False  # 恢复=翻回旧值


def test_only_in_backup_and_corrupt_and_partial(tmp_path):
    # 备份有 c9、live 没有 → only_in_backup
    root = _make_backup(tmp_path, "20260101-000001", "runB", [_result_line("c9")])
    _make_live(tmp_path, "runB", [_result_line("c1")])
    info = drill_run_dir(root / "runB", tmp_path / "runs")
    assert info["only_in_backup"] == ["c9"]
    assert info["revert_count"] == 0  # 共有用例 c1 无（这里备份只有 c9）——见下条专测共有

    # 非法 JSON results → corrupt
    bad = tmp_path / ".rejudge_backup" / "20260101-000002" / "runC"
    bad.mkdir(parents=True)
    (bad / "results.jsonl").write_text("{not json\n", encoding="utf-8")
    assert drill_run_dir(bad, tmp_path / "runs")["status"] == STATUS_CORRUPT

    # 缺 results.jsonl → partial
    p = tmp_path / ".rejudge_backup" / "20260101-000003" / "runD"
    p.mkdir(parents=True)
    (p / "summary.json").write_text("{}", encoding="utf-8")
    assert drill_run_dir(p, tmp_path / "runs")["status"] == STATUS_PARTIAL


def test_shared_case_flip_direction(tmp_path):
    # 共有用例：备份 passed=False，live passed=True → 恢复会翻回，且方向为 live→restored
    root = _make_backup(tmp_path, "20260101-000010", "runE", [_result_line("c1", passed=False)])
    _make_live(tmp_path, "runE", [_result_line("c1", passed=True)])
    info = drill_run_dir(root / "runE", tmp_path / "runs")
    assert info["revert_count"] == 1
    assert info["reverts"][0]["restored_to"]["passed"] is False


def test_stamp_status_takes_worst(tmp_path):
    root = _make_backup(tmp_path, "20260101-000100", "runOK", [_result_line("c1")])
    bad = root / "runBad"
    bad.mkdir()
    (bad / "results.jsonl").write_text("{oops\n", encoding="utf-8")
    stamp = drill_stamp(root, tmp_path / "runs")
    assert stamp["status"] == STATUS_CORRUPT  # 一个坏 run 拖垮整点分级
    assert stamp["ledger"]["parses"] is True


def test_load_verdicts_missing_is_ok(tmp_path):
    verdicts, ok = _load_verdicts(tmp_path / "nope.jsonl")
    assert verdicts == {} and ok is True  # 缺失 ≠ 解析失败，交由上层判 partial


def test_drill_id_is_deterministic():
    a = _drill_id("20260101", [{"stamp": "s1", "status": "restorable", "revert_total": 0}])
    b = _drill_id("20260101", [{"stamp": "s1", "status": "restorable", "revert_total": 0}])
    c = _drill_id("20260101", [{"stamp": "s1", "status": "corrupt", "revert_total": 0}])
    assert a == b and a != c and a.startswith("rbk-20260101-")


def test_run_drill_counts_and_readonly(tmp_path):
    _make_backup(tmp_path, "20260101-010000", "runX", [_result_line("c1")])
    _make_backup(tmp_path, "20260101-010001", "runY", [_result_line("c2")], ledger=False)
    backup_files = sorted(Path(tmp_path).rglob("*"))
    before = {p: (p.read_bytes() if p.is_file() else None) for p in backup_files}

    report = run_drill(tmp_path / ".rejudge_backup", tmp_path / "runs", generated_at="2026-01-01 00:00:00")
    assert report["stamp_count"] == 2
    assert report["restorable"] == 2
    assert report["drill_id"].startswith("rbk-20260101-")
    assert "dataset_epoch" in report

    # 只读底线：演练后所有文件字节一字未动
    after = {p: (p.read_bytes() if p.is_file() else None) for p in sorted(Path(tmp_path).rglob("*"))}
    assert after == before


def test_render_markdown_empty_and_full(tmp_path):
    empty = build_drill([], generated_at="2026-01-01 00:00:00")
    assert "未发现任何备份点" in render_markdown(empty)

    _make_backup(tmp_path, "20260101-020000", "runZ", [_result_line("c1", passed=False)])
    _make_live(tmp_path, "runZ", [_result_line("c1", passed=True)])
    report = run_drill(tmp_path / ".rejudge_backup", tmp_path / "runs", generated_at="2026-01-01 00:00:00")
    md = render_markdown(report)
    assert "撤回与回滚演练报告" in md and "runZ" in md and "恢复为" in md
