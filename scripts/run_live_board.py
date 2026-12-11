#!/usr/bin/env python3
"""一条命令：把一批真跑放进独立目录，跑完只对这批发画板——从源头保证不含历史。

为什么需要它
------------
`visualize_reports.py` 会把 `<reports-dir>/runs/**` 下**所有能解析的 per-run
`summary.json`**（顶层含 `strict_pass_rate`/`gate`）都画进同一张看板。若直接复用默认
的 `reports/runs`，历次真跑留下的 per-run 会一起进图——想"只要本场"就得手动圈目录。

本脚本把这件事固化成纪律：每一批都分配到一棵**独立目录**
`<reports-root>/runs-live/<batch_id>/`，其中

    runs/       ← run_batch 的 --output-root，per-run 明细落在这里（画板唯一数据源）
    batch-*/    ← run_batch 的批次汇总（rows-only），落在 runs/ 之外，不进画板
    charts/     ← 画板输出

跑完后再让 `visualize_reports.py --reports-dir` **只指向这一棵树**，画板天然只含本批，
不需要 `--latest-per-model`，也不受仓里其它历史 per-run 影响。

常用命令
--------
    python scripts/run_live_board.py --matrix models.json                 # 正式跑批并出图
    python scripts/run_live_board.py --matrix models.json --only deepseek-flash --open
    python scripts/run_live_board.py --matrix models.json --dry-run       # 0 成本预检布局

注意：`--dry-run` 不调模型、不产 per-run，画板会是空的——那是预期，不是脚本出错。
未知参数会原样透传给 run_batch（如 `--on-error stop`）。真实跑批会产生费用。
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN_BATCH = ROOT / "scripts" / "run_batch.py"
VISUALIZE = ROOT / "scripts" / "visualize_reports.py"


def plan_paths(reports_root: str, batch_id: str, root: Path = ROOT) -> dict:
    """算出本批的三棵子树。相对 reports_root 一律锚到 root，避免受当前工作目录影响。"""
    base = Path(reports_root)
    if not base.is_absolute():
        base = root / base
    batch_home = base / "runs-live" / batch_id
    return {
        "batch_home": batch_home,          # visualize 的 --reports-dir
        "output_root": batch_home / "runs",  # run_batch 的 --output-root
        "charts_dir": batch_home / "charts",  # visualize 的 --output-dir
    }


def build_run_batch_cmd(paths: dict, batch_id: str, matrix: str,
                        only: str = "", dry_run: bool = False,
                        extra: list[str] | None = None,
                        python: str | None = None, run_batch: Path = RUN_BATCH) -> list[str]:
    cmd = [python or sys.executable, str(run_batch),
           "--matrix", matrix,
           "--output-root", str(paths["output_root"]),
           "--batch-name", batch_id]
    if only:
        cmd += ["--only", only]
    if dry_run:
        cmd.append("--dry-run")
    if extra:
        cmd += list(extra)
    return cmd


def build_visualize_cmd(paths: dict, python: str | None = None,
                        visualize: Path = VISUALIZE) -> list[str]:
    return [python or sys.executable, str(visualize),
            "--reports-dir", str(paths["batch_home"]),
            "--output-dir", str(paths["charts_dir"])]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="独立目录跑一批并只对这批发画板（画板天然不含历史）")
    parser.add_argument("--matrix", default="models.json", help="模型清单 JSON（默认 models.json）")
    parser.add_argument("--batch-name", default="", help="批次目录名，默认 live-<时间戳>")
    parser.add_argument("--reports-root", default="reports", help="独立目录的锚点根，默认 reports")
    parser.add_argument("--only", default="", help="只跑指定模型，逗号分隔（透传 run_batch）")
    parser.add_argument("--dry-run", action="store_true", help="只校验不跑模型（0 成本，也不会出画板）")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="出图后自动用浏览器打开看板")
    args, extra = parser.parse_known_args(argv)

    batch_id = args.batch_name or time.strftime("live-%Y%m%d-%H%M%S")
    paths = plan_paths(args.reports_root, batch_id)
    paths["output_root"].mkdir(parents=True, exist_ok=True)

    run_cmd = build_run_batch_cmd(paths, batch_id, args.matrix,
                                  only=args.only, dry_run=args.dry_run, extra=extra)
    print("=" * 72)
    print(f"[live-board] 批次目录（独立、只此一场进画板）：{paths['batch_home']}")
    print("$ " + " ".join(run_cmd))
    print("=" * 72)
    run_code = subprocess.call(run_cmd, cwd=str(ROOT))
    print(f"\n[live-board] run_batch 退出码={run_code}（blocked=1 是门禁结论，不代表脚本失败）")

    if args.dry_run:
        # dry-run 不产 per-run，出图只会解析 0 份、返回码反而误导，直接跳过。
        print("[live-board] --dry-run 不产 per-run，跳过出图（正式跑批时才生成画板）。")
        return run_code

    vis_cmd = build_visualize_cmd(paths)
    print("$ " + " ".join(vis_cmd))
    vis_code = subprocess.call(vis_cmd, cwd=str(ROOT))

    dashboard = paths["charts_dir"] / "dashboard.html"
    print(f"\n[live-board] 画板输出目录：{paths['charts_dir']}")
    print(f"[live-board] 看板文件：{dashboard if dashboard.is_file() else '(未生成)'}")
    if args.open_browser and dashboard.is_file():
        subprocess.call(["open", str(dashboard)])
    return run_code if vis_code == 0 else (vis_code or 1)


if __name__ == "__main__":
    raise SystemExit(main())
