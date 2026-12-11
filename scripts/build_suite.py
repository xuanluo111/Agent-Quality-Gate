#!/usr/bin/env python3
"""构建可复现的 core / smoke 数据集，并输出审计清单。"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent))

from src.engine.dataset import (
    audit_cases,
    build_suite,
    dataset_sha256,
    dedupe_cases_detailed,
    duplicate_id_report,
    load_cases,
    select_smoke,
    write_jsonl,
)
from src.engine.lineage import dataset_epoch
from src.models.schema import TestCase


DEFAULT_INPUTS = [
    "cases/curated_cases.jsonl",
    "cases/regression.jsonl",
    "cases/t43_capability_expansion.jsonl",
]
DEFAULT_SMOKE_INPUTS = ["cases/curated_cases.jsonl", "cases/t43_capability_expansion.jsonl"]
# 新能力必须出现在冒烟集里，否则只能等全量评测才会暴露回归。
DEFAULT_MUST_INCLUDE = [
    "feature:state",
    "feature:provenance",
    "feature:correction",
    "feature:abstraction",
    "feature:attack-strategy",
]
# 通用能力扩展集每个家族只留一条快速回归探针，避免 20 条同族题挤掉旧高风险用例。
DEFAULT_SMOKE_ONCE = ["capability:data-analysis", "capability:fact-reliability"]

# `difficulty`／`env_type` 不在任何输入源里（三个源共 334 行实测 0 条带该两字段），
# 全靠 `--enrich-t43` 注入。漏它**不报错**：分类全塌成 unclassified、core 内容变、
# 指纹当场换一代（12-10 实测 `3d1afcb71bb78c99` → `4d4e81074db8c69b`）。而 `--dedupe-inputs`
# 去重后照样走到写盘，也会顺手重建 core——故闸必须落在**任何写操作之前**：
# `src.engine.dataset.build_suite()` 是先写盘后算 audit，事后检就晚了。
CLASSIFICATION_FIELDS = ("difficulty", "env_type")


def missing_classification_counts(paths: list[str]) -> dict:
    """按原始行统计缺分类字段的条数（不经 Schema，避免默认值歧义）。"""
    rows = 0
    missing = {field: 0 for field in CLASSIFICATION_FIELDS}
    for path in paths:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # 坏行交给 load_cases 去报错，此处不抢先定性
            if not isinstance(record, dict):
                continue
            rows += 1
            for field in CLASSIFICATION_FIELDS:
                if not record.get(field):
                    missing[field] += 1
    return {"rows": rows, "missing": missing}


def dedupe_file(path: Path) -> dict:
    """按 id 保留首条、原地重写。

    保留的行逐字原样写回（不重新序列化），坏行也不碰，交给 `load_cases` 去报错；
    同 id 但内容不同的条目算“冲突”：保留首条会把另一套场景丢掉，必须列出来让人改 id。
    """
    kept: list[str] = []
    seen: dict[str, dict] = {}
    dropped = 0
    conflicts: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        case_id = record.get("id")
        if case_id and case_id in seen:
            dropped += 1
            if seen[case_id] != record:
                conflicts.append(str(case_id))
            continue
        if case_id:
            seen[case_id] = record
        kept.append(line)
    if dropped:
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return {"path": str(path), "dropped": dropped, "conflicts": sorted(set(conflicts))}


def load_smoke_cases(paths: list[str], transform=None) -> list[TestCase]:
    """跨来源加载 smoke 候选；同 id 内容冲突或坏记录均失败关闭。"""
    combined: list[TestCase] = []
    for path in paths:
        cases, report = load_cases(path, dedupe=True)
        if report["parse_errors"] or report["validation_errors"]:
            raise ValueError(
                f"smoke 来源 {path} 存在解析或 Schema 校验失败，拒绝用残缺候选构建"
            )
        if transform is not None:
            cases = [transform(case) for case in cases]
        combined.extend(cases)
    unique, dedupe = dedupe_cases_detailed(combined)
    if dedupe["conflicts"]:
        raise ValueError(f"smoke 来源间同 id 内容冲突: {dedupe['conflicts'][:5]}")
    return unique


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Agent-Quality-Gate 数据集")
    parser.add_argument("--inputs", nargs="+", default=DEFAULT_INPUTS)
    parser.add_argument("--output", default="cases/core_suite.jsonl")
    parser.add_argument("--smoke", default="cases/smoke.jsonl")
    smoke_source = parser.add_mutually_exclusive_group()
    smoke_source.add_argument(
        "--smoke-source",
        help=f"单一 smoke 来源（兼容旧用法；默认 {DEFAULT_SMOKE_INPUTS[0]}）",
    )
    smoke_source.add_argument(
        "--smoke-inputs",
        nargs="+",
        default=DEFAULT_SMOKE_INPUTS,
        help="多个 smoke 来源（默认 curated + expansion）；跨来源按 id 去重，任一缺失或同 id 内容冲突时失败关闭",
    )
    parser.add_argument("--max-smoke", type=int, default=18)
    parser.add_argument(
        "--smoke-per-tag-limit",
        type=int,
        default=3,
        help="单个能力家族在 smoke 里最多占几个槽位（0 = 不限；不限会被单一家族吃满、挤掉存量高分用例）",
    )
    parser.add_argument(
        "--must-include",
        nargs="*",
        default=DEFAULT_MUST_INCLUDE,
        help="这些 tag 的用例强制进 smoke 并排在最前（传空字符串取消）",
    )
    parser.add_argument(
        "--smoke-once",
        nargs="*",
        default=DEFAULT_SMOKE_ONCE,
        help="每个 tag 只在 smoke 中保留一条代表，不参与后续补齐（传空字符串取消）",
    )
    parser.add_argument("--manifest", default="cases/suite_manifest.json")
    parser.add_argument(
        "--stamp-time",
        action="store_true",
        help="在 manifest 里写 generated_at（默认不写：时间戳会让重建后的工作树变脏，"
        "也会让按 manifest 哈希钉基线的 C07 约束审计误报改写）",
    )
    parser.add_argument(
        "--enrich-t43",
        action="store_true",
        help="显式补齐 C11/G2/R-L4 元数据；当前 fixture/沙箱实现标记为 programmatic",
    )
    parser.add_argument(
        "--oracle-audit",
        action="store_true",
        help="离线运行确定性 oracle 自检，并把实测 kill rate 写入 manifest（零模型调用）",
    )
    parser.add_argument(
        "--dedupe-inputs",
        action="store_true",
        help="先把输入文件按 id 去重（保留首条）再构建：重复条目只会让 --suite regression 白烧一遍钱",
    )
    parser.add_argument(
        "--allow-unclassified-metadata",
        action="store_true",
        help="逃生口：允许不注入分类元数据就重建 core。默认不允许——那种构建会静默换一代 dataset 指纹；"
        "用它还必须同时给出 --declare-epoch-switch 的切代理由",
    )
    parser.add_argument(
        "--declare-epoch-switch",
        metavar="REASON",
        default=None,
        help="与 --allow-unclassified-metadata 伴生的切代声明：一句可审计的理由，会连同新旧指纹写进 manifest。"
        "代际由数据集哈希算出、仓里没有独立的切代登记表，所以不留理由就不放行",
    )
    args = parser.parse_args()

    transform = None
    if args.enrich_t43:
        from src.engine.metadata import enrich_case_metadata

        transform = lambda case: enrich_case_metadata(case, env_type="programmatic")

    smoke_inputs = args.smoke_inputs or [args.smoke_source or DEFAULT_SMOKE_INPUTS[0]]
    missing_smoke = [path for path in smoke_inputs if not Path(path).is_file()]
    smoke_cases = None
    if missing_smoke:
        if args.smoke_inputs is not None:
            print(f"ERROR: smoke 来源不存在，拒绝构建: {missing_smoke}")
            return 1
        print(f"WARN: smoke 来源不存在，未生成 smoke: {missing_smoke}")
    else:
        try:
            smoke_cases = load_smoke_cases(smoke_inputs, transform)
        except ValueError as exc:
            print(f"ERROR: {exc}")
            return 1

    missing = [path for path in args.inputs if not Path(path).is_file()]
    for path in missing:
        print(f"WARN: 输入不存在，已忽略: {path}")
    inputs = [path for path in args.inputs if Path(path).is_file()]
    if not inputs:
        print("没有可用的输入数据集")
        return 1

    # 失败关闭：不带 --enrich-t43 而输入缺分类字段，必然洗出一个新代际。
    # 放在 --dedupe-inputs 之前：去重会原地重写输入文件，被拦下时不应已经改到了仓库。
    if not args.enrich_t43 and not args.allow_unclassified_metadata:
        probe = missing_classification_counts(inputs)
        blocked = {field: n for field, n in probe["missing"].items() if n}
        if blocked:
            preview = "、".join(f"{field} 缺 {n} 条" for field, n in blocked.items())
            print(
                f"ERROR: 未开 --enrich-t43，而输入里 {preview}（共 {probe['rows']} 行）。"
                "这两个分类字段全靠该 flag 注入，照此构建会把它们洗成 unclassified，"
                "core 内容变、dataset 指纹当场换一代——不是报错，是静默换代。"
                "确要产出未分类 core，请显式加 --allow-unclassified-metadata 并接受换代后果。"
            )
            return 1

    # 逃生口不得单独成立：一个 flag 就能在任何目录造出一代新数据集，而切代在本仓是
    # 受控事件（CONTRIBUTING：绝不为单项改动单独开切代窗口）。代际本身是由哈希算出来的，
    # 仓里没有可供比对的切代登记表，所以这里能做的最硬约束是「必须同时留下一句可审计的
    # 切代理由」：理由连同新旧指纹写进 manifest，让窗口内的人能看到这次换代是谁声明的。
    # 两条护栏都在任何写操作之前退出（含 --dedupe-inputs 的原地重写）。
    reason = str(args.declare_epoch_switch or "").strip()
    if args.allow_unclassified_metadata and not reason:
        print(
            "ERROR: --allow-unclassified-metadata 必须与 --declare-epoch-switch \"<切代理由>\" 同现。"
            "代际是 `dataset_sha256` 前 16 位、由数据内容算出，仓里没有独立的切代登记表："
            "只要这个 flag 单独生效，任何目录随手一跑都能合法造出新代际。"
            "现在用了逃生口就得同时写下一句可审计的理由（会连同新旧指纹写进 manifest）。"
            "本次未写任何文件。"
        )
        return 1
    if reason and not args.allow_unclassified_metadata:
        print(
            "ERROR: --declare-epoch-switch 只对 --allow-unclassified-metadata 有意义："
            "没开逃生口时本次构建根本不换代，留下这条声明就是一条无主记录。"
            "要么补上逃生口，要么去掉它。本次未写任何文件。"
        )
        return 1

    if args.dedupe_inputs:
        for path in inputs:
            removed = dedupe_file(Path(path))
            print(f"去重 {removed['path']}: 丢弃 {removed['dropped']} 条重复")
            if removed["conflicts"]:
                preview = ", ".join(removed["conflicts"][:10])
                print(
                    f"WARN: {removed['path']} 有 {len(removed['conflicts'])} 个 id 内容不同"
                    f"（已保留首条，另一套场景被丢弃，建议改成新 id）: {preview}"
                )

    # 构建前先看一眼原始行：`load_cases` 自己会去重，不去重前的重复在这里才看得见。
    for path in inputs:
        report = duplicate_id_report(path)
        print(
            f"id 校验(输入) {path}: {report['rows']} 行 / {report['unique_ids']} 唯一 / 重复 {report['duplicates']} 条"
        )

    result = build_suite(inputs, args.output, case_transform=transform)
    input_duplicates = sum(report["duplicates"] for report in result["load_reports"])
    print(f"core: {result['written']} 条 -> {args.output}")
    print(
        f"去重: {result['duplicates_removed'] + input_duplicates} 条"
        f"（输入内 {input_duplicates}，跨输入 {result['duplicates_removed']}）"
    )
    print(f"排除未支持工具用例: {len(result['excluded_unsupported'])} 条")
    for report in result["load_reports"]:
        if report["duplicate_conflicts"]:
            preview = ", ".join(report["duplicate_conflicts"][:10])
            print(
                f"WARN: {report['path']} 有 {len(report['duplicate_conflicts'])} 个 id 内容不同"
                f"（保留首条）: {preview}"
            )

    smoke_audit = None
    if smoke_cases is not None:
        smoke = select_smoke(
            smoke_cases,
            args.max_smoke,
            must_tags=args.must_include,
            per_tag_limit=args.smoke_per_tag_limit,
            once_tags=args.smoke_once,
        )
        write_jsonl(args.smoke, smoke)
        smoke_audit = audit_cases(smoke)
        print(f"smoke: {len(smoke)} 条 -> {args.smoke}")

    # 构建后必须无重复 id：差一条就是白烧一次真机调用，且统计分母跟着错。
    for label, path in (("core", args.output), ("smoke", args.smoke)):
        if not Path(path).is_file():
            continue
        report = duplicate_id_report(path)
        if report["duplicates"]:
            print(
                f"ERROR: {label} 仍有 {report['duplicates']} 条重复 id"
                f"（{report['rows']} 行 / {report['unique_ids']} 唯一）"
            )
            return 1
        print(f"id 校验 {label}: {report['rows']} 行 / {report['unique_ids']} 唯一 / 重复 0")

    oracle_audit = None
    if args.oracle_audit:
        from src.engine.judge import LayeredJudge
        from src.engine.oracle import selfcheck_suite

        core_cases, _ = load_cases(args.output, dedupe=True)
        oracle_audit = selfcheck_suite(LayeredJudge(client=None), core_cases)
        print(
            f"oracle: kill_rate={oracle_audit['oracle_kill_rate']} "
            f"capture_rate={oracle_audit['capture_rate']}（离线确定性自检）"
        )

    manifest = {
        "inputs": inputs,
        "missing_inputs": missing,
        "core": {
            "path": args.output,
            "written": result["written"],
            "duplicates_removed": result["duplicates_removed"],
            "input_duplicates": input_duplicates,
            "excluded_unsupported": result["excluded_unsupported"],
            "sha256": dataset_sha256(args.output),
            "audit": result["audit"],
            "load_reports": result["load_reports"],
        },
        "smoke": {
            "path": args.smoke,
            "written": smoke_audit["total"] if smoke_audit else 0,
            "sha256": dataset_sha256(args.smoke) if smoke_audit else "",
            "audit": smoke_audit,
        },
    }
    if args.stamp_time:
        # 默认不写时间戳：重建应当逐字节可复现，时间戳会让工作树变脏，
        # 也会让按 manifest 哈希钉基线的 C07 约束审计把一次正常重建误判成改写。
        manifest["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if args.smoke_inputs is not None:
        manifest["smoke"]["inputs"] = smoke_inputs
    if args.allow_unclassified_metadata:
        # 留痕：让「这次换代是声明过的」成为产物里可查的事实，而不是靠人回忆命令行了什么。
        manifest["epoch_switch"] = {
            "escape_hatch": True,
            "declared_reason": reason,
            "new_dataset_sha256": manifest["core"]["sha256"],
            "new_epoch": dataset_epoch(manifest["core"]["sha256"]),
        }
    if args.enrich_t43:
        manifest["t43"] = {
            "enriched": True,
            "default_env_type": "programmatic",
            "env_type_distribution": result["audit"]["by_env_type"],
            "difficulty_distribution": result["audit"]["by_difficulty"],
        }
    if oracle_audit is not None:
        manifest["oracle_audit"] = oracle_audit
    Path(args.manifest).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"manifest: {args.manifest}")

    core_audit = result["audit"]
    for name, key in (("JCV", "expected_variables_cases"), ("HITL", "hitl_cases"), ("fixture", "fixture_cases")):
        print(f"{name}: {core_audit[key]}")
    print(f"敏感度: {core_audit['by_sensitivity']}")
    if core_audit["unsupported_tools"]:
        print(f"WARN: 存在未支持工具: {core_audit['unsupported_tools']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
