"""prune_run_raw 单测：锁的是「回收旧批原始层时绝不误删证据与交付件」。

全离线、不碰真仓的 reports/：用 tmp 树 + 受控 tracked 集合，验证四条护栏——
git 读失败关闭、受保护前缀不删、含跟踪件的目录整目录跳过、keep-latest 分组正确、
默认 dry-run 不落刀。
"""
import os
from pathlib import Path

import prune_run_raw as pr


def _mk(root: Path, rel: str, mtime: float) -> Path:
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "payload.txt").write_text("x", encoding="utf-8")
    os.utime(d, (mtime, mtime))
    return d


# ---------- 护栏：git 读失败即失败关闭 ----------

def test_git_tracked_raises_on_failure(tmp_path, monkeypatch):
    class _R:
        returncode = 128
        stderr = b"not a git repository"

    monkeypatch.setattr(pr.subprocess, "run", lambda *a, **k: _R())
    try:
        pr.git_tracked(tmp_path)
        assert False, "git 失败时必须抛错（失败关闭），不得静默返回空集"
    except RuntimeError:
        pass


# ---------- 护栏②：交付 / 回滚前缀识别 ----------

def test_is_protected_covers_deliverables_and_rollback():
    for rel in (
        ".private_backup_20261117/cases",
        ".zip_backup_20261116",
        ".zip_backup_20261127/t43-r2",
        ".rejudge_backup/20261204",
        ".rejudge_logs/x",
        "reports/charts",
        "reports/charts/dashboard.html",
    ):
        assert pr.is_protected(rel), rel
    for rel in ("reports/batch-20261203-2117", "workspace/20261203-x", "reports/runs/batch-x"):
        assert not pr.is_protected(rel), rel


# ---------- 护栏①：目录内含跟踪件即命中 ----------

def test_contains_tracked_guard():
    tracked = {"reports/batch-a/summary.json", "reports/charts/01.png"}
    assert pr.contains_tracked("reports/batch-a", tracked)
    assert pr.contains_tracked("reports/batch-a/summary.json", tracked)
    assert not pr.contains_tracked("reports/batch-b", tracked)


# ---------- keep-latest：按 mtime 只保留每区域最近 N 批 ----------

def test_plan_keeps_latest_batch_and_prunes_older(tmp_path):
    _mk(tmp_path, "reports/batch-1", 1000.0)
    _mk(tmp_path, "reports/batch-2", 2000.0)
    _mk(tmp_path, "reports/batch-3", 3000.0)  # 最新
    dels, skipped = pr.plan_deletions(tmp_path, keep_latest=1, include_archives=False, tracked=set())
    deleted = {rel for rel, _ in dels}
    assert deleted == {"reports/batch-1", "reports/batch-2"}
    assert any(rel == "reports/batch-3" for rel, _ in skipped)


def test_plan_skips_batch_dir_holding_tracked_evidence(tmp_path):
    _mk(tmp_path, "reports/batch-old", 1000.0)
    _mk(tmp_path, "reports/batch-new", 2000.0)
    # batch-old 里有一份被 force-add 的证据件；即便 keep-latest=0，也必须整目录跳过。
    tracked = {"reports/batch-old/summary.json"}
    dels, skipped = pr.plan_deletions(tmp_path, keep_latest=0, include_archives=False, tracked=tracked)
    deleted = {rel for rel, _ in dels}
    assert deleted == {"reports/batch-new"}
    assert any(rel == "reports/batch-old" and "含 git 跟踪证据" in why for rel, why in skipped)


# ---------- archives 只在显式纳入时删；交付/回滚目录任何情况都不进删除集 ----------

def test_protected_and_archives_are_isolated(tmp_path):
    _mk(tmp_path, ".reports-archive-20261118", 900.0)
    _mk(tmp_path, ".rejudge_backup/20261204", 900.0)
    _mk(tmp_path, ".zip_backup_20261127/t43-r2", 900.0)
    _mk(tmp_path, ".private_backup_20261117/cases", 900.0)

    # 默认不含归档：轮转归档都不动。
    dels, _ = pr.plan_deletions(tmp_path, keep_latest=1, include_archives=False, tracked=set())
    assert {rel.split("/")[0] for rel, _ in dels} == set()

    # 纳入归档：.reports-archive-* 进删除集，但 rejudge/zip/private 永不进（既非候选又受保护）。
    dels, _ = pr.plan_deletions(tmp_path, keep_latest=1, include_archives=True, tracked=set())
    deleted = {rel for rel, _ in dels}
    assert deleted == {".reports-archive-20261118"}


# ---------- keep-epoch：现役代际的 run／workspace 哪怕不是最近批也不删 ----------

def _mk_run(root: Path, rel: str, mtime: float, epoch: str = "") -> Path:
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    if epoch:
        (d / "summary.json").write_text('{"dataset_epoch": "%s"}' % epoch, encoding="utf-8")
    (d / "results.jsonl").write_text("{}\n", encoding="utf-8")
    os.utime(d, (mtime, mtime))
    return d


def test_epoch_leaf_names_scan(tmp_path):
    _mk_run(tmp_path, "reports/runs/cur", 2000.0, epoch="3d1afcb71bb78c99")
    _mk_run(tmp_path, "reports/runs/old", 1000.0, epoch="aaaaaaaaaaaaaaaa")
    leaves = pr._epoch_leaf_names(tmp_path, "3d1afcb71bb78c99")
    assert leaves == {"cur"}
    # 空 epoch 不扫，避免无意义全量 rglob。
    assert pr._epoch_leaf_names(tmp_path, "") == set()


def test_keep_epoch_protects_current_run_and_workspace(tmp_path):
    _mk_run(tmp_path, "reports/runs/cur", 2000.0, epoch="3d1afcb71bb78c99")
    _mk_run(tmp_path, "reports/runs/old", 1000.0, epoch="")
    _mk_run(tmp_path, "workspace/cur", 2000.0)  # 同名 workspace，无 summary
    _mk_run(tmp_path, "workspace/old", 1000.0)
    # keep-latest=0 会删掉所有批；但现役代 cur（reports + workspace）必须因 epoch 护住。
    dels, skipped = pr.plan_deletions(
        tmp_path, keep_latest=0, include_archives=False, tracked=set(),
        keep_epoch="3d1afcb71bb78c99",
    )
    deleted = {rel for rel, _ in dels}
    assert deleted == {"reports/runs/old", "workspace/old"}
    assert any(rel == "reports/runs/cur" and "现役代际" in why for rel, why in skipped)
    assert any(rel == "workspace/cur" and "现役代际" in why for rel, why in skipped)


def test_main_keep_epoch_arg_flows(tmp_path, monkeypatch):
    _mk_run(tmp_path, "reports/runs/cur", 2000.0, epoch="deadbeefcafe1234")
    _mk_run(tmp_path, "reports/runs/old", 1000.0, epoch="")
    monkeypatch.setattr(pr, "git_tracked", lambda root: set())
    rc = pr.main(
        [
            "--root", str(tmp_path), "--keep-latest", "0",
            "--keep-epoch", "deadbeefcafe1234", "--execute",
        ]
    )
    assert rc == 0
    assert (tmp_path / "reports/runs/cur").is_dir()  # 现役代保住
    assert not (tmp_path / "reports/runs/old").exists()  # 旧代清掉


# ---------- main：默认 dry-run 不删；--execute 才落刀 ----------

def test_main_dry_run_deletes_nothing(tmp_path, monkeypatch, capsys):
    _mk(tmp_path, "reports/batch-1", 1000.0)
    _mk(tmp_path, "reports/batch-2", 2000.0)
    monkeypatch.setattr(pr, "git_tracked", lambda root: set())
    rc = pr.main(["--root", str(tmp_path), "--keep-latest", "1"])
    assert rc == 0
    assert (tmp_path / "reports/batch-1").is_dir()  # dry-run 不得删除
    assert (tmp_path / "reports/batch-2").is_dir()
    assert "dry-run" in capsys.readouterr().out


def test_main_execute_removes_prunable(tmp_path, monkeypatch):
    _mk(tmp_path, "reports/batch-1", 1000.0)
    _mk(tmp_path, "reports/batch-2", 2000.0)
    monkeypatch.setattr(pr, "git_tracked", lambda root: set())
    rc = pr.main(["--root", str(tmp_path), "--keep-latest", "1", "--execute"])
    assert rc == 0
    assert not (tmp_path / "reports/batch-1").exists()  # 旧批已删
    assert (tmp_path / "reports/batch-2").is_dir()  # 最新批保留
