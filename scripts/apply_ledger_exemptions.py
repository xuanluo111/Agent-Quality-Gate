#!/usr/bin/env python3
"""台账豁免落账工具：默认只读预检，`--execute` 才写，签字必须 ACCEPTOR 本人。

背景：`reports/ledger_cluster_recommendations.md` 建议对退役/非现役模型的
190 条待签 Critical 批量豁免（历史事实追认，不删不归档）。逐条手签易错，
本工具把写动作收敛为三个字段：`risk_accepted_by` / `accept_reason` /
`accepted_epoch`——口径与 `src/engine/ownership.py` 完全同源（复用
`needs_acceptance` / `acceptance_state` / `ACCEPTOR_ALLOWLIST`），不另起炉灶。

安全设计（失败关闭优先于一切）：
- 默认 dry-run：只打印候选与将写字段，台账文件字节不动；
- 候选集（默认／批量模式）= 「待签 Critical（unsigned）」∩「模型不在现役名单」；现役模型的
  任何条目一律不进批量候选——A 线由人工逐条处置，批量豁免无权带走；
- 定向豁免（`--case-ids-file`）：给了该参数，候选集改为「名单命中的 case_id ∩ 待签
  unsigned Critical」，**放开现役模型限制**（这是人工簇级签字的正路）。除现役过滤外，
  其余守卫一律不变：只盖尚未签字的、acceptor 须在名单、reason 须非空、代际锚须在、
  候选为 0 拒绝；缺文件／空名单失败关闭；dry-run 会打印将被写的全部 key 以核对爆炸半径；
- `--acceptor` 不在 `ACCEPTOR_ALLOWLIST`、`--reason` 为空、现役名单为空（仅批量模式）、
  `--execute` 时候选为 0，四类情形一律退出码 1 且不写；
- 写入前先备份台账（同目录 `.bak-` 时间戳），只改候选条目的三个签字字段，
  顶层元数据与其他条目一个字节不动；
- 已签/无效签（expired、invalid_actor 等）条目跳过不覆盖，跳过数进汇总。`--renew-expired` 是
  唯一例外：它把候选口径从 `unsigned` 换成 `expired`（跨代未重签），用于「人复核后续签」。
  续期**不放开任何其它守卫**——签字人仍须在名单、理由仍须非空、默认仍 dry-run 打印全量 key、
  默认仍不碰现役模型条目（现役那条须另配 `--case-ids-file` 逐条定向）；并且**新理由必须与该
  条目旧理由不同文案**，同文案刷 `accepted_epoch` 等于机械续期，会把「重新看过一遍」这个唯一
  价值抹平，因此按跳过处理；
- `--execute` 时候选非空却写入 0 条（全被跳过）同样退出码 1 且不落盘，不允许「看似成功」。
- CJ2（12-27 拍板）：可选 `--follow-up` 登记「豁免之后的跟进物」，三选一强校验——`crit-*`
  判据 ID（须在 `docs/quality/08-判据生命周期登记.md` 在案）／测试节点（须是已跟踪 tests/
  里真实存在的 `def`）／库内已跟踪文档路径。三选一均不成立即退出码 1，**自由文本进不来**——
  登记字段一旦接受散文，就会变成没有人读的垃圾场。校验通过后 `follow_up` 随签字三字段一起
  落账；不传该参数则不登记（与 12-06 存量批行为一致，存量不补录）。

用法：
    .venv/bin/python scripts/apply_ledger_exemptions.py                 # 批量预检
    .venv/bin/python scripts/apply_ledger_exemptions.py --execute \
        --acceptor xuanluo111 --reason "模型退役，历史失败事实承认并保留记录"  # 拍板后
    .venv/bin/python scripts/apply_ledger_exemptions.py --case-ids-file c6.txt \
        --execute --acceptor xuanluo111 --reason "现役逐条豁免带披露"  # 簇级定向签字
    .venv/bin/python scripts/apply_ledger_exemptions.py --renew-expired      # 跨代续期预检
    .venv/bin/python scripts/apply_ledger_exemptions.py --renew-expired \
        --execute --acceptor xuanluo111 --reason "12-12 复核：退役线不再复跑，追认继续有效"
    .venv/bin/python scripts/apply_ledger_exemptions.py --case-ids-file c7.txt \
        --execute --acceptor xuanluo111 --reason "豁免待复核条" \
        --follow-up "crit-guidance-hit"                             # CJ2：带跟进物签字
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, OrderedDict, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.engine.ownership import (  # noqa: E402
    ACCEPTOR_ALLOWLIST,
    _key,
    acceptance_state,
    needs_acceptance,
)

DEFAULT_LEDGER = "reports/risk_ledger.json"
DEFAULT_MODELS = "models.json"
CRITERION_REGISTRY = "docs/quality/08-判据生命周期登记.md"

# 候选口径的两个状态集：签字一律只认 `acceptance_state()` 的返回值，不另判字段。
UNSIGNED = frozenset({"unsigned"})        # 首次签字
RENEW_STATES = frozenset({"expired"})     # 跨代未重签 → 复核后续签（--renew-expired）


def load_json_dict(path: Path, label: str) -> dict:
    """读 JSON 对象；缺失、损坏、非字典一律失败关闭。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"[exempt] {label}不可读: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"[exempt] {label}结构非法（非 JSON 对象）: {path}")
    return data


def active_models_from(models_path: Path) -> List[str]:
    """现役名单：`models.json` 顶层 `models` 列即现役（退役项在 disabled_models）。"""
    data = load_json_dict(models_path, "models.json")
    models = data.get("models")
    if not isinstance(models, list):
        raise SystemExit(f"[exempt] models.json 缺 models 列表: {models_path}")
    names = [str(m.get("name") or "").strip() for m in models if isinstance(m, dict)]
    return [n for n in names if n]


def exemption_candidates(
    entries: Dict[str, dict], current_epoch: str, active: List[str],
    want_states: frozenset = UNSIGNED,
) -> "OrderedDict[str, dict]":
    """待签 Critical ∩ 非现役模型；现役条目一律不入候选（防批量豁免带走 A 线）。

    `want_states` 只决定收哪些签字状态：首签传 `UNSIGNED`，跨代续期传 `RENEW_STATES`。
    现役过滤与 `needs_acceptance` 两道闸对两种口径一律生效。
    """
    active_set = set(active)
    out: "OrderedDict[str, dict]" = OrderedDict()
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("model") or "") in active_set:
            continue
        if needs_acceptance(entry) and acceptance_state(entry, current_epoch) in want_states:
            out[_key(entry)] = entry
    return out


def read_case_ids(path: Path) -> List[str]:
    """读定向名单：每行一个 case_id，忽略空行与 `#` 注释。

    缺文件、读失败、或解析后为空——一律失败关闭（SystemExit），宁可不写不可错写。
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"[exempt] 定向名单不可读: {path}: {exc}") from exc
    ids: List[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            ids.append(s)
    if not ids:
        raise SystemExit(f"[exempt] 定向名单为空或全为注释，无目标可签: {path}")
    return ids


def targeted_candidates(
    entries: Dict[str, dict], current_epoch: str, case_ids: List[str],
    want_states: frozenset = UNSIGNED,
) -> "OrderedDict[str, dict]":
    """定向候选：case_id 命中名单 ∩ 待签 unsigned Critical（放开现役限制）。

    与批量模式的唯一差别是不看现役名单；其余完全同源：`needs_acceptance` 过滤掉
    非 Critical／非 open／已 resolved，`want_states` 决定收首签（`unsigned`）还是
    跨代续期（`expired`）。同一 case_id 若多模型都待签会全量命中——爆炸半径由
    dry-run 打印的 key 列表揭示。
    """
    want = set(case_ids)
    out: "OrderedDict[str, dict]" = OrderedDict()
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("case_id") or "") not in want:
            continue
        if needs_acceptance(entry) and acceptance_state(entry, current_epoch) in want_states:
            out[_key(entry)] = entry
    return out


def tracked_files(root: Path) -> set:
    """已跟踪文件集合（关 core.quotepath，与 verify 同口径）；git 不可用即失败关闭。"""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files"],
        cwd=root, capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise SystemExit(f"[exempt] git ls-files 执行失败（rc={proc.returncode}）：无法核对 --follow-up 指向")
    return set(proc.stdout.splitlines())


def validate_follow_up(value: str, root: Path, listed: set) -> str:
    """CJ2 回写物三选一强校验，校验不过一律 SystemExit（自由文本进不来）。

    - `crit-*`：判据 ID 须在 08 号判据生命周期登记表里在案（词边界整词命中）；
    - 测试节点（`test_*` 或 `path::node`）：节点须是已跟踪 tests/ 里真实存在的 `def`；
    - 其余按文档路径：须是已跟踪且在盘的库内文件。
    返回归一化后的值（测试节点补全成 `relpath::node`，文档路径剥掉 `./` 前缀）。
    """
    v = value.strip()
    if not v:
        raise SystemExit("[exempt] --follow-up 为空串：要么不传该参数，要么给三选一实值")
    if v.startswith("crit-"):
        registry = root / CRITERION_REGISTRY
        try:
            text = registry.read_text(encoding="utf-8")
        except OSError as exc:
            raise SystemExit(f"[exempt] 判据登记表不可读: {registry}: {exc}") from exc
        if not re.search(rf"\b{re.escape(v)}\b", text):
            raise SystemExit(
                f"[exempt] --follow-up 判据 ID {v!r} 不在登记表 {CRITERION_REGISTRY}：先登记判据再签字"
            )
        return v
    if "::" in v or v.startswith("test_"):
        node, module = (v.split("::")[-1].strip(), v.split("::")[0].strip() if "::" in v else "")
        candidates = [
            rel for rel in listed
            if rel.startswith("tests/") and rel.endswith(".py")
            and (not module or rel == module or rel.endswith("/" + module) or rel.endswith(module))
        ]
        for rel in sorted(candidates):
            source = (root / rel).read_text(encoding="utf-8")
            if re.search(rf"^\s*(async\s+)?def {re.escape(node)}\(", source, re.MULTILINE):
                return f"{rel}::{node}"
        raise SystemExit(
            f"[exempt] --follow-up 测试节点 {v!r} 在已跟踪 tests/ 里找不到对应 def：拒绝登记幻想中的测试"
        )
    rel = v.lstrip("./")
    if rel in listed and (root / rel).is_file():
        return rel
    raise SystemExit(
        f"[exempt] --follow-up {v!r} 不是 crit-* 判据 ID、真实测试节点或库内已跟踪文档，三选一均不成立：拒绝自由文本"
    )


def group_by_model(candidates: "OrderedDict[str, dict]") -> List[Tuple[str, int, List[str]]]:
    """按模型汇总 (model, 条数, 样例 case_id≤3)，排序确定性：条数降序→模型名。"""
    by_model: Dict[str, List[str]] = {}
    for entry in candidates.values():
        by_model.setdefault(str(entry.get("model") or ""), []).append(
            str(entry.get("case_id") or "")
        )
    rows = [
        (model, len(ids), sorted(ids)[:3])
        for model, ids in by_model.items()
    ]
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows


def apply_signatures(
    entries: Dict[str, dict],
    candidate_keys: List[str],
    acceptor: str,
    reason: str,
    epoch: str,
    allow_states: frozenset = UNSIGNED,
    follow_up: str = "",
) -> Tuple[int, int]:
    """就地写签字字段（＋可选 CJ2 回写物），返回 (写入数, 跳过数)。调用前必须已完成全部前置校验。"""
    written = skipped = 0
    for key in candidate_keys:
        entry = entries.get(key)
        if not isinstance(entry, dict):
            skipped += 1
            continue
        # 只盖 allow_states 指定状态的条目；invalid_actor／signed 等一律留给人工逐条处置。
        if acceptance_state(entry, epoch) not in allow_states:
            skipped += 1
            continue
        # 续期必须换一句理由：同文案刷 accepted_epoch 就是机械续期，等于把「人重新看过一遍」
        # 这个唯一价值抹掉，所以按跳过处理而不是静默覆盖。首签不存在这条约束。
        if "expired" in allow_states and str(entry.get("accept_reason") or "").strip() == reason:
            skipped += 1
            continue
        entry["risk_accepted_by"] = acceptor
        entry["accept_reason"] = reason
        entry["accepted_epoch"] = epoch
        if follow_up:
            entry["follow_up"] = follow_up
        written += 1
    return written, skipped


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="台账豁免落账（默认只读预检）")
    ap.add_argument("--ledger", default=DEFAULT_LEDGER)
    ap.add_argument("--models", default=DEFAULT_MODELS, help="现役名单来源")
    ap.add_argument("--acceptor", default="", help="签字人，须在 ACCEPTOR_ALLOWLIST")
    ap.add_argument("--reason", default="", help="豁免理由，随条目永久落账")
    ap.add_argument("--epoch", default="", help="缺省取台账顶层 dataset_epoch")
    ap.add_argument(
        "--case-ids-file", default="",
        help="定向豁免：仅名单内 case_id（放开现役），每行一个；与默认批量模式互斥",
    )
    ap.add_argument(
        "--renew-expired", action="store_true",
        help="跨代续期：候选口径由「待签 unsigned」换成「跨代失效 expired」，其余守卫一律不变",
    )
    ap.add_argument(
        "--follow-up", default="",
        help="CJ2 回写物（三选一强校验）：crit-* 判据 ID／测试节点／库内已跟踪文档路径；不传则不登记",
    )
    ap.add_argument("--execute", action="store_true", help="真正写入（默认 dry-run）")
    args = ap.parse_args(argv)

    root = Path(__file__).resolve().parents[1]
    follow_up = ""
    if args.follow_up:
        follow_up = validate_follow_up(args.follow_up, root, tracked_files(root))

    ledger_path = Path(args.ledger)
    data = load_json_dict(ledger_path, "台账")
    entries = data.get("entries")
    if not isinstance(entries, dict):
        raise SystemExit(f"[exempt] 台账结构非法（缺 entries 字典）: {ledger_path}")

    epoch = args.epoch or str(data.get("dataset_epoch") or "")
    if not epoch:
        raise SystemExit("[exempt] 代际锚缺失：台账无 dataset_epoch 且未传 --epoch，失败关闭")
    active = active_models_from(Path(args.models))

    renew = bool(args.renew_expired)
    # 续期只换「收哪个签字状态」，现役过滤／needs_acceptance／四类失败关闭一律复用首签那套。
    want = RENEW_STATES if renew else UNSIGNED
    if args.case_ids_file:
        # 定向模式：放开现役过滤，但现役名单为空不作为拦阻条件（不参与筛选）。
        case_ids = read_case_ids(Path(args.case_ids_file))
        candidates = targeted_candidates(entries, epoch, case_ids, want)
        mode = "定向续期" if renew else "定向豁免"
        state = "跨代失效 expired" if renew else "待签 unsigned"
        print(f"[exempt] 代际={epoch}｜模式={mode}（case_id={len(case_ids)} 个，已放开现役限制）")
        print(f"[exempt] 定向候选（名单命中 × {state} Critical）= {len(candidates)} 条")
        for key in candidates:
            print(f"  · {key}")
    else:
        if not active:
            raise SystemExit("[exempt] 现役名单为空，候选集会吞掉全部待签条目，失败关闭")
        candidates = exemption_candidates(entries, epoch, active, want)
        print(f"[exempt] 代际={epoch}｜现役={len(active)} 个：{'、'.join(active)}")
        # 两条文案分开写，不共用模板：默认模式那一句必须与引入续期前逐字一致，
        # 既有测试和历史夜跑日志都在按整串比对它。
        if renew:
            print(f"[exempt] 续期候选（跨代失效 expired × 非现役）= {len(candidates)} 条")
        else:
            print(f"[exempt] 豁免候选（待签 Critical × 非现役）= {len(candidates)} 条")
        for model, count, samples in group_by_model(candidates):
            print(f"  - {model}: {count} 条（样例 {'、'.join(samples)}）")
        # 续期一次要刷掉上百条 accepted_epoch，且这批条目历史上都已被签过一遍——光看样例数不足以
        # 核对爆炸半径，所以这一分支额外逐 key 打印全量。默认（首签）分支保持原汇总格式不变。
        if renew:
            print("[exempt] 续期全量 key（execute 前请逐条核对）：")
            for key in candidates:
                print(f"  · {key}")

    if not args.execute:
        suffix = f"（CJ2 回写物将登记：follow_up={follow_up}）" if follow_up else ""
        print(f"[exempt] dry-run：未写入。确认无误后加 --execute --acceptor --reason。{suffix}")
        return 0

    # —— 以下任何一条不满足都不允许走到写文件 ——
    if args.acceptor not in ACCEPTOR_ALLOWLIST:
        print(f"[exempt] 拒绝执行：签字人 {args.acceptor!r} 不在 ACCEPTOR_ALLOWLIST。", file=sys.stderr)
        return 1
    if not args.reason.strip():
        print("[exempt] 拒绝执行：--reason 为空，不可追溯的签字比不签更糟。", file=sys.stderr)
        return 1
    if not candidates:
        # 「候选 0」在续期模式下有一种极易误读成因：台账顶层 dataset_epoch 还没被新代跑批刷新，
        # 于是所有旧签相对旧锚仍是 signed 而非 expired。此时不是没有待办，而是时机未到——
        # 不点破就会被当成"无需续期"静默放过。默认路径的文案保持与引入续期前逐字一致。
        hint = (
            " 续期模式先回查台账顶层 dataset_epoch 是否已被新代跑批刷新：台账仍记旧代时，"
            "旧代签字相对旧锚判 signed 而非 expired，候选必然为 0——续期须在跑批落账之后进行。"
            if renew
            else ""
        )
        print(
            "[exempt] 拒绝执行：候选为 0，疑似现役口径或代际漂移，先回查预检输出。" + hint,
            file=sys.stderr,
        )
        return 1

    written, skipped = apply_signatures(
        entries, list(candidates.keys()), args.acceptor, args.reason.strip(), epoch, want,
        follow_up=follow_up,
    )
    # 候选非空却一条没写＝全部被跳过（状态漂移或续期时理由与旧值同文案）。此时既不备份也不
    # 落盘，直接判失败——绝不允许「退出码 0 但台账一字未改」这种看似成功的结果。
    if not written:
        print(
            f"[exempt] 拒绝落盘：候选 {len(candidates)} 条却写入 0（全部被跳过——回查条目签字状态，"
            "续期时 --reason 不得与旧理由同文案）。",
            file=sys.stderr,
        )
        return 1
    backup = ledger_path.with_name(f"{ledger_path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    backup.write_bytes(ledger_path.read_bytes())
    # 与 update_risk_ledger 落盘风格一致（indent=2、中文不转义）；顶层元数据不动。
    ledger_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[exempt] 已写入 {written} 条（跳过 {skipped}），备份：{backup.name}")
    if follow_up:
        print(f"[exempt] CJ2 回写物已登记：follow_up={follow_up}")
    print("[exempt] 收尾必做：重跑 scripts/triage_ledger.py 与 make verify 复核数字。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
