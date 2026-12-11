"""run_live_board 单测：锁的是「每批进独立目录、画板只扫本批、绝不混历史」这条纪律。

全离线、不碰真仓的 reports/、不调任何模型：只验路径装配、命令拼装，以及最关键的
——run_batch 落在 runs/ 之外的批次汇总不会被 visualize 的扫描 glob 命中。
"""
import json
from pathlib import Path

import run_live_board as rlb


# ---------- 目录装配 ----------

def test_plan_paths_puts_everything_under_isolated_batch_home(tmp_path):
    paths = rlb.plan_paths(str(tmp_path), "live-20261210-1200")
    home = tmp_path / "runs-live" / "live-20261210-1200"
    assert paths["batch_home"] == home
    assert paths["output_root"] == home / "runs"
    assert paths["charts_dir"] == home / "charts"


def test_relative_reports_root_is_anchored_to_repo_root():
    # 相对路径必须锚到 ROOT，不能随当前工作目录漂移
    paths = rlb.plan_paths("reports", "live-x", root=Path("/repo"))
    assert paths["batch_home"] == Path("/repo/reports/runs-live/live-x")


def test_absolute_reports_root_is_respected(tmp_path):
    paths = rlb.plan_paths(str(tmp_path), "live-x")
    assert paths["batch_home"].is_absolute()


# ---------- 核心保证：批次汇总落在 visualize 扫描范围之外 ----------

def test_batch_rollup_is_not_in_visualize_scan_scope(tmp_path):
    paths = rlb.plan_paths(str(tmp_path), "live-x")
    # 模拟 run_batch 产物：per-run 落 output_root/<run_id>/，批次汇总落 output_root.parent/batch-<id>/
    run = paths["output_root"] / "live-x-deepseek-flash"
    run.mkdir(parents=True)
    (run / "summary.json").write_text(
        json.dumps({"strict_pass_rate": 90.0, "gate": {"status": "passed"}}), encoding="utf-8")
    rollup = paths["output_root"].parent / "batch-live-x"
    rollup.mkdir(parents=True)
    (rollup / "summary.json").write_text(
        json.dumps({"batch_id": "live-x", "rows": []}), encoding="utf-8")
    assert paths["output_root"].parent == paths["batch_home"]  # 汇总同级、不在 runs 里

    runs_dir = paths["batch_home"] / "runs"
    hits = sorted({*runs_dir.glob("*/summary.json"), *runs_dir.glob("*/*/summary.json")})
    assert run / "summary.json" in hits
    assert rollup / "summary.json" not in hits


def test_visualize_cmd_points_only_at_this_batch_home(tmp_path):
    paths = rlb.plan_paths(str(tmp_path), "live-x")
    cmd = rlb.build_visualize_cmd(paths)
    assert cmd[cmd.index("--reports-dir") + 1] == str(paths["batch_home"])
    assert cmd[cmd.index("--output-dir") + 1] == str(paths["charts_dir"])


# ---------- run_batch 命令拼装 ----------

def test_build_run_batch_cmd_always_pins_output_root_and_batch_name(tmp_path):
    paths = rlb.plan_paths(str(tmp_path), "live-x")
    cmd = rlb.build_run_batch_cmd(paths, "live-x", "models.json", python="PY")
    assert cmd[:2] == ["PY", str(rlb.RUN_BATCH)]
    assert cmd[cmd.index("--matrix") + 1] == "models.json"
    assert cmd[cmd.index("--output-root") + 1] == str(paths["output_root"])
    assert cmd[cmd.index("--batch-name") + 1] == "live-x"


def test_build_run_batch_cmd_forwards_only_dryrun_and_extra(tmp_path):
    paths = rlb.plan_paths(str(tmp_path), "live-x")
    cmd = rlb.build_run_batch_cmd(
        paths, "live-x", "models.json",
        only="deepseek-flash", dry_run=True, extra=["--on-error", "stop"], python="PY")
    assert cmd[cmd.index("--only") + 1] == "deepseek-flash"
    assert "--dry-run" in cmd
    # 未知参数原样透传，且落在末尾不覆盖前面的关键项
    assert cmd[-2:] == ["--on-error", "stop"]


def test_build_run_batch_cmd_omits_blank_only(tmp_path):
    paths = rlb.plan_paths(str(tmp_path), "live-x")
    cmd = rlb.build_run_batch_cmd(paths, "live-x", "models.json", only="", python="PY")
    assert "--only" not in cmd
    assert "--dry-run" not in cmd


# ---------- main() 分支：dry-run 不出图、真跑才出图 ----------

def _stub_call(recorder, code=0):
    def _call(cmd, *a, **k):
        recorder.append(cmd)
        return code
    return _call


def test_main_dry_run_skips_visualize(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(rlb.subprocess, "call", _stub_call(calls))
    rc = rlb.main(["--matrix", "models.json", "--dry-run",
                   "--reports-root", str(tmp_path), "--batch-name", "live-x"])
    assert rc == 0
    assert len(calls) == 1  # 只调了 run_batch
    assert "run_batch.py" in calls[0][1]
    assert "--dry-run" in calls[0]
    assert not any("visualize_reports.py" in " ".join(c) for c in calls)  # dry-run 不出图


def test_main_real_run_invokes_both_in_order(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(rlb.subprocess, "call", _stub_call(calls))
    rlb.main(["--matrix", "models.json",
              "--reports-root", str(tmp_path), "--batch-name", "live-x"])
    assert len(calls) == 2
    assert "run_batch.py" in calls[0][1]
    assert "visualize_reports.py" in calls[1][1]
    # 画板只扫本批独立树：--reports-dir 必须落在 runs-live/live-x
    reports_dir = calls[1][calls[1].index("--reports-dir") + 1]
    assert reports_dir.endswith("runs-live/live-x")
    # 真跑透传的未知参数落到 run_batch 命令里
    assert not any("--dry-run" in c for c in calls)
