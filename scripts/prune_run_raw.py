#!/usr/bin/env python3
"""回收历次评测的本机原始层，只保留最近若干批；硬保护证据与交付件。

对应用户诉求「以后真跑只留当次数据，归档不咋看」：

  run_batch 每跑一次会新建 `reports/batch-<ts>/`、`reports/runs/<run_id>/`、
  `workspace/<run_id>/`，这些都被 `.gitignore` 排除，纯本机磁盘。跨代劣化判定读的是
  `reports/risk_ledger.json`（独立持久件），`pass^k` 读同 run 内的 repeat——**都不依赖
  这里的历史原始层**，故清理旧批不破坏门禁逻辑与对外招牌数（招牌数的一手 summary 是
  被 force-add 的 git 跟踪件，受下面护栏①保护）。

三条不可退让的护栏（任一命中即跳过该项，绝不删）：
  ① 任何含 git 跟踪文件的目录整目录跳过——保护被 `git add -f` 入库的 summary 一手证据；
     `git ls-files` 读失败则整体失败关闭（拒绝删任何东西）。
  ② 交付 / 回滚类前缀默认永不删：`.private_backup*`、`.zip_backup*`、`.rejudge_backup`、
     `.rejudge_logs`、`reports/charts`——它们不是评测历史噪声，而是交付物备份与重判回滚点。
  ③ 默认 dry-run，只有显式 `--execute` 才真正落刀。

用法：
  python scripts/prune_run_raw.py                      # 预览：会删哪些、各省多少（不删）
  python scripts/prune_run_raw.py --keep-latest 1      # 每个区域只留最近 1 批
  python scripts/prune_run_raw.py --include-archives    # 连 .reports-archive-*/ 等轮转归档一起纳入
  python scripts/prune_run_raw.py --keep-epoch <现役代>  # 护住现役代，哪怕它不是最近批；hash 读 `README.md`「数据集」节，勿照抄示例
  python scripts/prune_run_raw.py --execute             # 确认清单后真正删除
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 护栏②：交付物 / 回滚点，默认永不删（名字前缀匹配顶层目录）。
PROTECTED_TOP_PREFIXES = (
    ".private_backup",
    ".zip_backup",
    ".rejudge_backup",
    ".rejudge_logs",
)
# 护栏②：仓库内相对路径（精确或前缀）保护的子树。
PROTECTED_REL_PATHS = ("reports/charts",)

# keep-latest 分组用的「区域」：reports/batch-* 全归一批，runs/reruns/workspace 各自一批，
# .reports-archive-* 等轮转归档归 archives 一批（archives 不受 keep 约束）。
_ARCHIVE_TOPS = (".reports-archive-", ".workspace-archive-")


def git_tracked(root: Path) -> set[str]:
    """root 下所有被 git 跟踪文件（相对 root 的 posix 路径）。失败抛错——失败关闭。

    带 `-c core.quotepath=false`，否则含非 ASCII 的仓库路径会被转义成假路径，
    使护栏①「目录是否含跟踪件」误判（见 verify 第 29 项同源口径）。
    """
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "git ls-files 读取失败，拒绝删除任何文件以免误伤入库证据："
            + proc.stderr.decode("utf-8", errors="replace").strip()
        )
    return {p for p in proc.stdout.decode("utf-8").split("\0") if p}


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def is_protected(rel: str) -> bool:
    """护栏②判定：顶层目录名命中交付/回滚前缀，或落在受保护相对子树内。"""
    top = rel.split("/", 1)[0]
    if top.startswith(PROTECTED_TOP_PREFIXES):
        return True
    for pr in PROTECTED_REL_PATHS:
        if rel == pr or rel.startswith(pr + "/"):
            return True
    return False


def contains_tracked(rel_dir: str, tracked: set[str]) -> bool:
    """护栏①判定：rel_dir 目录内（含子层）是否有任一 git 跟踪文件。"""
    prefix = rel_dir.rstrip("/") + "/"
    return any(t == rel_dir or t.startswith(prefix) for t in tracked)


def dir_size(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        if f.is_file() or f.is_symlink():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


def _epoch_leaf_names(root: Path, epoch: str) -> set[str]:
    """扫描 reports/ 下的 summary.json／config.json，返回「含该 dataset_epoch 的 run 目录名」集合。

    只读 summary.json／config.json（小件），不碰 50730 行的 journal；hash 为 16 位十六进制，
    子串命中足够安全（几乎不可能误命中）。这些叶名同时用于护住 `workspace/<run_id>`
    （run_id 与 reports 里的 run 目录同名），确保现役代的逐 run trace（results.jsonl）
    与执行工作区都不会被清掉——那是不重烧 token 做离线复判的唯一输入。
    """
    leaves: set[str] = set()
    reports = root / "reports"
    if not epoch or not reports.is_dir():
        return leaves
    for name in ("summary.json", "config.json"):
        for jf in reports.rglob(name):
            try:
                if epoch in jf.read_text("utf-8", errors="ignore"):
                    leaves.add(jf.parent.name)
            except OSError:
                continue
    return leaves


def _protected_by_epoch(rel: str, epoch_leaves: set[str]) -> bool:
    """候选目录是否属于受保护代际：自身叶名命中，或子树里含命中的 run 目录（护住分组层）。"""
    if not epoch_leaves:
        return False
    if Path(rel).name in epoch_leaves:
        return True
    # 分组目录（如 reports/runs/t43new-core3）本身不叫 run_id，但其子目录叫——子树命中即整组保留。
    return any(part in epoch_leaves for part in Path(rel).parts)


def _area_of(rel: str) -> str:
    """把候选目录归入 keep-latest 分组所用的区域名。"""
    if rel.startswith("reports/batch-"):
        return "reports_batch"
    if rel.startswith("reports/runs/"):
        return "reports_runs"
    if rel.startswith("reports/reruns/"):
        return "reports_reruns"
    if rel.startswith("workspace/"):
        return "workspace"
    top = rel.split("/", 1)[0]
    if top.startswith(_ARCHIVE_TOPS):
        return "archives"
    return top


def candidate_dirs(root: Path, include_archives: bool) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    reports = root / "reports"
    if reports.is_dir():
        for p in reports.glob("batch-*"):
            if p.is_dir():
                out.append((_rel(root, p), p))
        for sub in ("runs", "reruns"):
            d = reports / sub
            if d.is_dir():
                for p in d.iterdir():
                    if p.is_dir():
                        out.append((_rel(root, p), p))
    ws = root / "workspace"
    if ws.is_dir():
        for p in ws.iterdir():
            if p.is_dir():
                out.append((_rel(root, p), p))
    if include_archives:
        for p in root.iterdir():
            if p.is_dir() and (p.name.startswith(".reports-archive-") or p.name.startswith(".workspace-archive-")):
                out.append((_rel(root, p), p))
    return out


def plan_deletions(
    root: Path,
    keep_latest: int,
    include_archives: bool,
    tracked: set[str],
    keep_epoch: str = "",
) -> tuple[list[tuple[str, int]], list[tuple[str, str]]]:
    """返回 (deletions[(rel, bytes)], skipped[(rel, reason)])。纯计算，不落刀。

    keep_epoch 非空时，凡属该代际的 run／workspace 一律受保护（不删），
    以免砸掉「不重烧 token 做离线复判」的唯一输入（results.jsonl + 执行工作区）。
    """
    epoch_leaves = _epoch_leaf_names(root, keep_epoch)
    candidates = candidate_dirs(root, include_archives)
    areas: dict[str, list[tuple[str, Path]]] = {}
    for rel, path in candidates:
        areas.setdefault(_area_of(rel), []).append((rel, path))

    deletions: list[tuple[str, int]] = []
    skipped: list[tuple[str, str]] = []
    for area, items in areas.items():
        # 按 mtime 新→旧；同 mtime 用名字兜底，保证可复现排序。
        items.sort(key=lambda rp: (rp[1].stat().st_mtime, rp[0]), reverse=True)
        for idx, (rel, path) in enumerate(items):
            if is_protected(rel):
                skipped.append((rel, "受保护：交付/回滚目录，默认不删"))
                continue
            if _protected_by_epoch(rel, epoch_leaves):
                skipped.append((rel, f"受保护：现役代际 {keep_epoch} 的复判输入，不删"))
                continue
            # 非归档区域保留最近 keep_latest 批；archives 全部视为可弃旧归档。
            if area != "archives" and idx < keep_latest:
                skipped.append((rel, f"保留：{area} 区域最近 {keep_latest} 批之一"))
                continue
            if contains_tracked(rel, tracked):
                skipped.append((rel, "含 git 跟踪证据，整目录跳过（护栏①）"))
                continue
            deletions.append((rel, dir_size(path)))
    return deletions, skipped


def execute_deletions(root: Path, deletions: list[tuple[str, int]]) -> list[str]:
    removed = []
    for rel, _ in deletions:
        target = root / rel
        if target.exists():
            shutil.rmtree(target)
            removed.append(rel)
    return removed


def human(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024 or unit == "GB":
            return f"{val:.1f}{unit}"
        val /= 1024
    return f"{val:.1f}GB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回收历次评测的本机原始层，硬保护证据与交付件")
    parser.add_argument("--root", default=str(ROOT), help="仓库根（默认脚本上级目录）")
    parser.add_argument("--keep-latest", type=int, default=1, help="每个区域保留最近 N 批（默认 1）")
    parser.add_argument("--include-archives", action="store_true", help="一并清理 .reports-archive-*/ 等轮转归档")
    parser.add_argument(
        "--keep-epoch",
        default="",
        help="保护该 dataset_epoch 的 run／workspace（现役代离线复判的唯一输入），哪怕不是最近批也不删",
    )
    parser.add_argument("--execute", action="store_true", help="真正删除（默认只预览）")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if args.keep_latest < 0:
        print("--keep-latest 不能为负")
        return 2

    try:
        tracked = git_tracked(root)
    except RuntimeError as exc:
        print(f"⛔ {exc}")
        return 1  # 失败关闭：读不到跟踪清单就不删任何东西

    deletions, skipped = plan_deletions(
        root, args.keep_latest, args.include_archives, tracked, keep_epoch=args.keep_epoch
    )
    total_bytes = sum(b for _, b in deletions)

    print(f"仓库根：{root}")
    print(
        f"git 跟踪件：{len(tracked)} 个 | keep-latest={args.keep_latest} | "
        f"include-archives={args.include_archives} | keep-epoch={args.keep_epoch or '(未设)'}"
    )
    print("=" * 72)
    print(f"将删除 {len(deletions)} 个目录，预计回收 {human(total_bytes)}：")
    for rel, b in deletions:
        print(f"  - {rel}  ({human(b)})")
    print("-" * 72)
    print(f"跳过 {len(skipped)} 个（受保护 / 保留 / 含证据）：")
    for rel, why in skipped:
        print(f"  · {rel} → {why}")
    print("=" * 72)

    if not args.execute:
        print("[dry-run] 未删除任何文件。确认无误后加 --execute 真正执行。")
        return 0
    if not deletions:
        print("没有可删项，未执行任何删除。")
        return 0

    removed = execute_deletions(root, deletions)
    print(f"已删除 {len(removed)} 个目录，回收约 {human(total_bytes)}。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
