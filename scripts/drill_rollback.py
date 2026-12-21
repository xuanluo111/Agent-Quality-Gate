#!/usr/bin/env python3
"""P0-4 撤回与回滚演练（只读、零模型、不改状态、不切代、默认不落盘）。

用途（对应 06 §六 行 32 的窗口 B / P0-4）：`rejudge.py` 重判前会把 `results.jsonl /
report.md / summary.json` 与 `risk_ledger.json` 备份到 `.rejudge_backup/<时间戳>/` 作为
**回滚点**——但仓库里从来没有东西**验证过这些回滚点真能复原**。本脚本是一次「演练」：
只读地证明每个备份点**完整可复原**，并量化「若真回滚，哪些用例结论会翻回去」——**不实际执行回滚**。

它锚定仓库内唯一真实的回滚机制（`rejudge.backup_run` 落盘布局），而非另造一套。

五条底线（写进设计）：

1. **只读**：只读 `.rejudge_backup/**` 与对应 live `reports/runs/**/results.jsonl`，
   **绝不写、不删、不移**任何备份或 run 产物；默认只打印，`--json/--md` 才写用户指定路径。
2. **完整性核验**：逐备份文件取 sha256 + 能否解析（jsonl / json），把每个 stamp 分为
   `restorable / partial / corrupt`——这是「能不能回滚」的证据，不是「已回滚」。
3. **模拟恢复（dry）**：把备份的结论视图（`case_id → passed/strict_passed/fail_reason`）
   与该 run 的 **live** 结论对比，列出「恢复会把哪些用例从 live 现状翻回备份旧值」。
   live run 不在盘 → `live_run_absent`（诚实缺口，纪律 6：不拿「没差异」冒充「复原一致」）。
4. **编号可追溯**：`drill_id` 由「日期 + 可复原 stamp 集合摘要」确定性派生，同输入同 id；
   报告带当前 `dataset_epoch` 作 provenance。
5. **不阻断**：演练即证据产物，退出码恒 0；是否据此回滚由人裁决，本脚本不代劳。

用法：
    python scripts/drill_rollback.py                       # 扫全部 .rejudge_backup/** 打印
    python scripts/drill_rollback.py --stamp 20261204-095837 --json /tmp/rbk.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.append(str(Path(__file__).resolve().parent.parent))

from src.engine.dataset import dataset_sha256  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BACKUP_ROOT = ROOT / ".rejudge_backup"
DEFAULT_LIVE_ROOT = ROOT / "reports" / "runs"
DEFAULT_DATASET = "cases/core_suite.jsonl"

# 备份点里每个 run 目录的三件套（与 rejudge.backup_run 的名单严格一致）。
BACKUP_RUN_FILES = ("results.jsonl", "report.md", "summary.json")
LEDGER_FILE = "risk_ledger.json"

# 结论视图字段：恢复会翻回的就是这三项（与 result 落盘对象同源）。
VERDICT_FIELDS = ("passed", "strict_passed", "fail_reason")

# 单个 run 备份的可复原分级。
STATUS_RESTOREABLE = "restorable"
STATUS_PARTIAL = "partial"  # 三件套残缺（如缺 results.jsonl）
STATUS_CORRUPT = "corrupt"  # 命中文件但解析不了 → 回滚会写坏状态
STATUS_WORST_ORDER = (STATUS_RESTOREABLE, STATUS_PARTIAL, STATUS_CORRUPT)


def _digest(path: Path) -> Optional[str]:
    """文件字节摘要；不可读（缺失 / 权限）返回 None，不臆造。"""
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _load_verdicts(path: Path) -> Tuple[Dict[str, dict], bool]:
    """解析 `results.jsonl` → {case_id: {verdict...}}；返回 (map, ok)。

    `ok=False` 表示文件存在但读不出（OSError / 非法 JSON）→ 调用方据此判 `corrupt`；
    文件不存在返回 ({}, True)（缺失由上层按 `partial` 处理，不算解析失败）。
    """
    if not path.is_file():
        return {}, True
    verdicts: Dict[str, dict] = {}
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return {}, False
    for line in content.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            return {}, False
        result = rec.get("result") if isinstance(rec, dict) else None
        if not isinstance(result, dict):
            continue
        case_id = result.get("case_id") or rec.get("case_id") or ""
        verdicts[str(case_id)] = {field: result.get(field) for field in VERDICT_FIELDS}
    return verdicts, True


def _stamp_dirs(backup_root: Path) -> List[Path]:
    if not backup_root.is_dir():
        return []
    return sorted((p for p in backup_root.iterdir() if p.is_dir()), key=lambda p: p.name)


def _worst(statuses: Sequence[str]) -> str:
    worst = STATUS_RESTOREABLE
    for st in statuses:
        if STATUS_WORST_ORDER.index(st) > STATUS_WORST_ORDER.index(worst):
            worst = st
    return worst


def drill_run_dir(run_dir: Path, live_root: Path) -> dict:
    """演练单个 run 备份点：核验三件套完整性 + 模拟恢复会翻回哪些结论（零写入）。"""
    files: Dict[str, Optional[str]] = {}
    for name in BACKUP_RUN_FILES:
        fp = run_dir / name
        files[name] = _digest(fp) if fp.is_file() else None

    results_path = run_dir / "results.jsonl"
    backup_verdicts, parse_ok = _load_verdicts(results_path)
    if not results_path.is_file():
        status = STATUS_PARTIAL  # 无 results.jsonl，谈不上"结论可复原"
    elif not parse_ok:
        status = STATUS_CORRUPT
    else:
        status = STATUS_RESTOREABLE

    live_path = live_root / run_dir.name / "results.jsonl"
    live_present = live_path.is_file()
    reverts: List[dict] = []
    only_in_backup: List[str] = []
    if status == STATUS_RESTOREABLE and live_present:
        live_verdicts, live_ok = _load_verdicts(live_path)
        for case_id, bv in sorted(backup_verdicts.items()):
            if case_id not in live_verdicts:
                only_in_backup.append(case_id)
                continue
            lv = live_verdicts[case_id]
            if lv != bv:
                # 恢复 = 把 live 现状 lv 翻回备份旧值 bv。
                reverts.append({"case_id": case_id, "live": lv, "restored_to": bv})

    return {
        "run": run_dir.name,
        "files": files,
        "status": status,
        "backup_case_count": len(backup_verdicts),
        "live_run_present": live_present,
        "revert_count": len(reverts),
        "reverts": reverts[:50],  # 报告只展示前 50 条差异，计数不受截断影响
        "reverts_truncated": len(reverts) > 50,
        "only_in_backup": only_in_backup[:50],
    }


def drill_stamp(stamp_dir: Path, live_root: Path) -> dict:
    """演练一个时间戳备份点：ledger 完整性 + 其下每个 run 备份点。"""
    ledger_path = stamp_dir / LEDGER_FILE
    ledger_present = ledger_path.is_file()
    ledger_parses = True
    if ledger_present:
        try:
            json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ledger_parses = False

    run_dirs = sorted((p for p in stamp_dir.iterdir() if p.is_dir()), key=lambda p: p.name)
    runs = [drill_run_dir(rd, live_root) for rd in run_dirs]
    run_statuses = [r["status"] for r in runs]
    if not ledger_parses:
        run_statuses.append(STATUS_CORRUPT)
    status = _worst(run_statuses) if run_statuses else STATUS_PARTIAL

    return {
        "stamp": stamp_dir.name,
        "status": status,
        "ledger": {
            "present": ledger_present,
            "digest": _digest(ledger_path) if ledger_present else None,
            "parses": ledger_parses,
        },
        "runs": runs,
        "revert_total": sum(r["revert_count"] for r in runs),
    }


def _drill_id(date_tag: str, stamps: Sequence[dict]) -> str:
    """确定性编号：只对"可复原且存在非空回滚差异"的备份点取摘要，同输入同 id。"""
    signature = sorted(
        f"{s['stamp']}::{s['status']}::{s['revert_total']}" for s in stamps
    )
    digest = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    return f"rbk-{date_tag}-{digest}"


def _current_epoch() -> str:
    try:
        return dataset_sha256(DEFAULT_DATASET)[:16]
    except (OSError, ValueError):
        return ""


def build_drill(stamps: Sequence[dict], *, generated_at: str) -> dict:
    """把逐备份点演练汇成一份报告（含编号、代际 provenance、可复原/损坏计数）。"""
    by_status: Dict[str, int] = {st: 0 for st in STATUS_WORST_ORDER}
    for s in stamps:
        by_status[s["status"]] = by_status.get(s["status"], 0) + 1
    date_tag = generated_at[:10].replace("-", "")
    return {
        "schema_version": 1,
        "drill_id": _drill_id(date_tag, stamps),
        "generated_at": generated_at,
        "dataset_epoch": _current_epoch(),
        "stamp_count": len(stamps),
        "restorable": by_status.get(STATUS_RESTOREABLE, 0),
        "partial": by_status.get(STATUS_PARTIAL, 0),
        "corrupt": by_status.get(STATUS_CORRUPT, 0),
        "revert_total": sum(s["revert_total"] for s in stamps),
        "stamps": list(stamps),
    }


def run_drill(
    backup_root: Path,
    live_root: Path,
    *,
    only_stamps: Optional[Sequence[str]] = None,
    generated_at: str = "",
) -> dict:
    dirs = _stamp_dirs(backup_root)
    if only_stamps:
        wanted = set(only_stamps)
        dirs = [d for d in dirs if d.name in wanted]
    generated_at = generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stamps = [drill_stamp(d, live_root) for d in dirs]
    return build_drill(stamps, generated_at=generated_at)


def render_markdown(report: dict) -> str:
    lines = [
        "# P0-4 撤回与回滚演练报告",
        "",
        f"- 演练编号：`{report['drill_id']}`",
        f"- 生成时间：{report['generated_at']}",
        f"- 数据集代际：`{report['dataset_epoch'] or '未知'}`",
        f"- 备份点：{report['stamp_count']} 个｜可复原 {report['restorable']} · 残缺 {report['partial']} · 损坏 {report['corrupt']}",
        f"- 若回滚将翻回的结论总数（模拟，未执行）：{report['revert_total']}",
        "",
        "> 本演练只读校验回滚点完整性并模拟恢复差异，**未对任何备份或 live 产物做写/删**。",
        "",
    ]
    if not report["stamps"]:
        lines.append("（未发现任何备份点：`.rejudge_backup/` 为空或不存在）")
        return "\n".join(lines) + "\n"
    for s in report["stamps"]:
        ledger = s["ledger"]
        ledger_desc = "缺" if not ledger["present"] else ("可解析" if ledger["parses"] else "**解析失败**")
        lines.append(f"## 备份点 `{s['stamp']}` — {s['status']}")
        lines.append(f"- risk_ledger.json：{ledger_desc}")
        if not s["runs"]:
            lines.append("- （该备份点下无 run 子目录）")
        for r in s["runs"]:
            tag = "live 不在盘（无法验证复原一致）" if not r["live_run_present"] else f"回滚将翻回 {r['revert_count']} 条"
            lines.append(
                f"- `{r['run']}`：{r['status']}｜备份用例 {r['backup_case_count']}｜{tag}"
                + ("（差异已截断，仅显示前 50）" if r["reverts_truncated"] else "")
            )
            for rv in r["reverts"][:10]:
                frm, to = rv["live"], rv["restored_to"]
                lines.append(
                    f"    - `{rv['case_id']}`：live passed={frm['passed']}/strict={frm['strict_passed']}"
                    f" → 恢复为 passed={to['passed']}/strict={to['strict_passed']}"
                )
        lines.append("")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="P0-4 撤回与回滚演练（只读、零模型、不改状态）")
    parser.add_argument("--backup-root", default=str(DEFAULT_BACKUP_ROOT), help="回滚点根目录（默认 .rejudge_backup）")
    parser.add_argument("--live-root", default=str(DEFAULT_LIVE_ROOT), help="live run 根目录（用于模拟恢复差异比对）")
    parser.add_argument("--stamp", action="append", default=[], help="只演练指定 stamp（可重复或逗号分隔；不给则扫全部）")
    parser.add_argument("--json", default="", help="把报告 JSON 写到此路径（不给则只打印、不落盘）")
    parser.add_argument("--md", default="", help="把人读报告写到此路径（不给则不落盘）")
    args = parser.parse_args()

    only = {token.strip() for entry in args.stamp for token in entry.split(",") if token.strip()} or None
    report = run_drill(Path(args.backup_root), Path(args.live_root), only_stamps=only)

    print(render_markdown(report))
    print(f"[drill] 备份点 {report['stamp_count']} 个：可复原 {report['restorable']} · 残缺 {report['partial']} · 损坏 {report['corrupt']} · 模拟翻回 {report['revert_total']} 条")

    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[drill] JSON 已写 {args.json}")
    if args.md:
        Path(args.md).write_text(render_markdown(report), encoding="utf-8")
        print(f"[drill] Markdown 已写 {args.md}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
