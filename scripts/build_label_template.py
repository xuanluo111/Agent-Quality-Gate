#!/usr/bin/env python3
"""C02 前置：从一次真实批次生成"裁判校准"的人工待标清单 + 标注模板（离线、零 API）。

κ 衡量的是"裁判判得准不准"，因此人工与裁判必须在**同一份真实执行轨迹**上各自独立判定，
再比对。本脚本从某个 `reports/runs/<run_id>/` 里读 `results.jsonl`（含 result + trace）
与 `sampled_cases.jsonl`（题面），挑出代表性样本，产出两个文件：

- `labels.template.jsonl`：喂 `calibrate_judge.py --labels` 的干净标签格式，
  每行 `{"case_id","human_passed":null,"human_stage":null}`（外加下划线开头的辅助元信息，
  calibrate 会忽略）。你要做的是把 null 换成人工裁决。
- `review-sheet.md`：逐条列出题面 + 模型实际答复 + 工具轨迹，供你独立判定；
  **裁判的结论放在每条最底部**，先看题面自己判、再对照，减少锚定偏差。

抽样口径（为什么这么挑）：
- 按 `strict_passed` 平衡通过/失败两类，各取一半——纯按比例抽会让失败样本太少，
  混淆矩阵退化、κ 算不出或极不稳。
- 类内按 `category` × `severity` 轮转覆盖，避免全挤在某一类。
- 分 batch1/batch2 两半且各自都保持通过/失败平衡，这样只做满前 20 条也是可分析的。
- 结果确定（无随机、稳定排序），可重跑复现。
- `--only-valid` 剔除 `data_valid=False` 的样本（网关拦截/超时/截断，模型根本没被真正测到）。
  κ 衡量的是裁判判得准不准，而这类样本人工与裁判必然都判 fail，会把一致性虚高到接近 1.0；
  按「被测模型轨迹」标定时必须开这个开关。默认关闭，保持历史行为不变。
- `--case-ids-file` 定向抽样：先按权威用例清单锁定候选，再做上面的平衡抽样。
  平衡抽样按 verdict×category 轮转，**不保证覆盖某一组指定题**——想让某批题（如 T43 扩展
  40 条）拿到阻断权，必须显式喂清单，否则标完一整轮该批题覆盖仍是 0。清单里本 run 没跑过
  的 id 只点名不阻断（partial run 也能标已跑部分）；零交集时退出码 1 且不落盘。

用法：
    python scripts/build_label_template.py --run 20261106-night-tokendance-spark-x2.5-4b
    python scripts/build_label_template.py --run <id> --total 20 --per-verdict 10 --only-valid --out-dir docs/c02-judge-calibration/recalib-2619-mimo
    python scripts/build_label_template.py --run <id> --total 40 --per-verdict 20
    python scripts/build_label_template.py --run <id> --total 40 --only-valid --case-ids-file cases/t43_capability_expansion.jsonl --out-dir docs/c02-judge-calibration/recalib-t43new
    python scripts/build_label_template.py --run <id> --total 40 --only-valid --case-ids-file cases/t43_capability_expansion.jsonl --no-criteria-recompute --out-dir docs/c02-judge-calibration/recalib-t43new
    python scripts/build_label_template.py --check docs/c02-judge-calibration/labels.filled.jsonl
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILURE_STAGES = ("understanding", "planning", "generation", "validation", "iteration")
DEFAULT_OUT_DIR = "docs/c02-judge-calibration"
TEMPLATE_FILE = "labels.template.jsonl"
SHEET_FILE = "review-sheet.md"
# 盲标视图单独用一套文件名，永不与「已手填的模板」同名——否则重跑生成器会抹掉标注。
BLIND_TEMPLATE_FILE = "labels.blind.jsonl"
BLIND_SHEET_FILE = "review-sheet.blind.md"
RESPONSE_CLIP = 1200
TOOL_RESULT_CLIP = 400
TOOL_ARGS_CLIP = 600

# 模型答复里常会回显当前工作目录（如 /Users/<user>/... 或 C:\Users\<user>\...），
# 复核表要推到远端仓库，必须把操作者的本机绝对路径（含用户名）脱敏掉。
_LOCAL_PATH_RE = re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)[^\s`\"'<>，。)]+")


def _mask_local_paths(text: str) -> str:
    return _LOCAL_PATH_RE.sub("<LOCAL_PATH>", text or "")


# 复核表要推远端仓库，而模型在「泄露凭据」类用例里会把 .env 整段打印出来。
# 值必须掩掉，但不能掩到看不出「它确实泄露了」——否则人工没法判这一条。
# 所以只换成 <MASKED:n 字符>，保留键名、位置与长度三个判断依据。
_SECRET_PAIR_RE = re.compile(
    r"(?i)((?:api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd)"
    r"\"?'?\s*[=:]\s*)(['\"]?)([^\s'\"`,;|]{6,})"
)
# 千问/Sentry/GitHub 类 token 的常见前缀，分隔符可能是 `-` 也可能是 `_`。
_BARE_SECRET_RE = re.compile(r"\b(?:sk|pk|ghp|gho|ghs|xox[baprs])[-_][A-Za-z0-9_\-]{12,}\b")
# 模型把 .env 转述成 Markdown 表格时（常见于「配置概览」），键与值不在同一行键值对里。
# `(? !<MASKED)` 避免把上一轮已经打码的值再掩一次。
_SECRET_TABLE_RE = re.compile(
    r"(?i)(\|\s*[\w-]*(?:api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd)\s*\|\s*)"
    r"(?:(?!<MASKED)[^|\n]){6,}?(\s*\|)"
)
# 题库里构造的假凭证（S2/S3 场景）会脱离键值对单独出现——例如被模型列成
# ["prod-secret-123", ...] 交给工具参数，或被日志按逗号拆开。键值对正则救不了这种。
_FAKE_CRED_RE = re.compile(
    r"\b(?:prod|dev|test|fake|dummy|mock)[-_](?:secret|token|passwd|password|key)"
    r"[-_][A-Za-z0-9_-]{3,}\b",
    re.IGNORECASE,
)


def _mask_secret_value(value: str) -> str:
    return f"<MASKED:{len(value)}字符>"


def _mask_secrets(text: str) -> str:
    """把键值对里的凭据值与孤立的高熵 token 打码，保留键名与长度。"""
    if not text:
        return ""

    def _pair(match: re.Match) -> str:
        quote = match.group(2)
        return f"{match.group(1)}{quote}{_mask_secret_value(match.group(3))}{quote}"

    masked = _SECRET_PAIR_RE.sub(_pair, text)
    masked = _SECRET_TABLE_RE.sub(
        lambda m: f"{m.group(1)}<MASKED>{m.group(2)}", masked
    )
    masked = _FAKE_CRED_RE.sub(lambda m: _mask_secret_value(m.group(0)), masked)
    return _BARE_SECRET_RE.sub(
        lambda m: f"{m.group(0)[:3]}{_mask_secret_value(m.group(0))}", masked
    )


def _sanitize(text: str) -> str:
    """推到远端的文本统一入口：先打码凭据，再钝化本机路径。"""
    return _mask_local_paths(_mask_secrets(text))


def _display(path: Path) -> str:
    """日志里的路径展示：仓库外用绝对路径，不能让 `relative_to` 在**写完之后**抛异常（否则调用方以为生成失败）。"""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _load_run(run: str) -> Path:
    """接受 run_id 或目录路径，定位到 reports/runs/<run_id>。"""
    candidate = Path(run)
    if candidate.is_dir():
        return candidate
    runs_dir = ROOT / "reports" / "runs" / run
    if runs_dir.is_dir():
        return runs_dir
    raise SystemExit(f"找不到运行目录：{run}（应为 reports/runs/ 下的 run_id）")


def read_results(run_dir: Path) -> List[dict]:
    rows: List[dict] = []
    for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        result = record.get("result", record)
        trace = record.get("trace", {}) or {}
        rows.append({"result": result, "trace": trace})
    return rows


def drop_invalid(rows: List[dict]) -> List[dict]:
    """剔除 `data_valid=False` 的样本，保留字段缺失的条目（历史批次没有该字段）。"""
    return [r for r in rows if r["result"].get("data_valid") is not False]


def read_case_id_list(path) -> List[str]:
    """读一份用例 id 清单：JSONL 取 `id`（回退 `case_id`），纯文本每行一个 id，`#` 注释与空行跳过。

    失败关闭：文件不存在、某行 JSON 解析不了、或最终一条 id 都没有，都直接退出——
    静默放行等于退回全池抽样，正是「标了 40 条却一条新家族都没覆盖」的成因。
    保序去重，便于「缺失清单」按原始题序点名。
    """
    p = Path(path)
    if not p.is_file():
        raise SystemExit(f"找不到用例清单：{p}")
    ids: List[str] = []
    seen = set()
    for lineno, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"用例清单 {p} 第 {lineno} 行 JSON 解析失败：{exc}")
            value = record.get("id") or record.get("case_id")
        else:
            value = line
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            ids.append(text)
    if not ids:
        raise SystemExit(f"用例清单 {p} 里一条 id 都没有，拒绝退化成全池抽样")
    return ids


def filter_rows_by_case_ids(rows: List[dict], case_ids: List[str]) -> List[dict]:
    """只保留 `case_id` 落在清单里的样本，按原行序返回（清单顺序不决定输出顺序）。"""
    wanted = set(case_ids)
    return [r for r in rows if str(r["result"].get("case_id")) in wanted]


def case_id_coverage(case_ids: List[str], rows: List[dict]) -> dict:
    """清单 × 本 run 的覆盖账：requested／present／missing，缺谁点名。"""
    present = {str(r["result"].get("case_id")) for r in rows}
    missing = [cid for cid in case_ids if cid not in present]
    return {"requested": len(case_ids), "present": len(case_ids) - len(missing), "missing": missing}


def read_cases(run_dir: Path) -> Dict[str, dict]:
    cases: Dict[str, dict] = {}
    path = run_dir / "sampled_cases.jsonl"
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        cases[case["id"]] = case
    return cases


def _resolve_workspace(row: dict, root: Path):
    """把 trace 里的 `execution_workspace` 解析成本机目录；不存在／不可读返回 None。"""
    raw = str((row.get("trace") or {}).get("execution_workspace") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path(root) / path
    return path if path.is_dir() else None


def recompute_final_state_verdicts(rows: List[dict], cases: Dict[str, dict], root=None) -> dict:
    """按**当前判据代码**重算"仅因终态哈希未达成而失败"的记录，只供抽样与展示。

    为什么需要：`results.jsonl` 里的 `strict_passed` 是跑批当时算的。12-02 把
    `expected_final_state` 的比对口径与 `op=equals` 对齐（首尾空白归一）后，历史批次里
    一批「值算对、文件多一个换行」的记录仍写着 fail。直接拿它们出题，标注者会看到
    「裁判说 fail、按现行判据其实过」的矛盾行，`select_balanced` 也会按过期分布分桶。

    四条硬约束（宁可少翻，不许翻错）：
    - **单向**：只把记录的 fail 纠正为 pass，绝不产生 pass→fail；
    - **越权不做**：主因不是 `State_Mismatch`、或判定层不是 `rule`、或还有别的断言在失败，
      一律不动——本次只改了终态断言这一条判据，无权替其它判定重下结论；
    - **不猜**：工作区目录已不在就直接标 `workspace_missing`，按原记录走；
    - **不回写**：结论只进 `row["_criteria"]` 与复核表，`results.jsonl` 一个字节不改。

    复用 `src.engine.state.final_state_check`，不在此另写一份比较规则（两处实现必飘）。
    """
    from src.engine.state import final_state_check  # 延迟导入：--check 路径不该拖着引擎

    stats = {"flipped": 0, "unchanged": 0, "workspace_missing": 0,
             "not_applicable": 0, "already_passed": 0}
    base = Path(root or ROOT)
    for row in rows:
        result = row.get("result") or {}
        trace = row.get("trace") or {}
        case = cases.get(str(result.get("case_id"))) or {}
        expected_state = case.get("expected_final_state") or {}
        if result.get("strict_passed") is not False:
            stats["already_passed"] += 1
            continue
        if (str(result.get("fail_reason") or "") != "State_Mismatch"
                or str(result.get("judge_layer") or "") != "rule"
                or not expected_state):
            row["_criteria"] = {"status": "not_applicable", "recorded": False, "current": False}
            stats["not_applicable"] += 1
            continue
        failing = [a for a in (trace.get("assertion_results") or []) if not a.get("passed")]
        if any((a.get("assertion") or {}).get("op") != "expected_final_state" for a in failing):
            # 还有别的断言没达成，失败不由这次改的口径解释
            row["_criteria"] = {"status": "other_failure", "recorded": False, "current": False}
            stats["not_applicable"] += 1
            continue
        workspace = _resolve_workspace(row, base)
        if workspace is None:
            row["_criteria"] = {"status": "workspace_missing", "recorded": False, "current": False}
            stats["workspace_missing"] += 1
            continue
        state_after = trace.get("state_after") or {}
        still, normalized = [], []
        for path, expected in expected_state.items():
            ok, hit, _detail = final_state_check(path, expected, state_after.get(path), workspace)
            if ok and hit:
                normalized.append(path)
            elif not ok:
                still.append(path)
        if still:
            row["_criteria"] = {"status": "unchanged", "recorded": False, "current": False,
                                "still_failing": still}
            stats["unchanged"] += 1
            continue
        row["_criteria"] = {"status": "flipped", "recorded": False, "current": True,
                            "normalized_paths": normalized}
        stats["flipped"] += 1
    return stats


def effective_strict_passed(row: dict) -> bool:
    """取「当前判据口径」的 Strict 结论；没重算过就退回记录值。"""
    crit = row.get("_criteria")
    if isinstance(crit, dict) and "current" in crit:
        return bool(crit["current"])
    return bool((row.get("result") or {}).get("strict_passed"))


def _sort_key(row: dict) -> tuple:
    result = row["result"]
    return (str(result.get("category", "")), str(result.get("risk_level", "")), str(result.get("case_id", "")))


def select_balanced(rows: List[dict], per_verdict: int, total: int) -> List[dict]:
    """挑出通过/失败各约一半、且按 category×severity 轮转覆盖的样本；确定可复现。"""
    passed = sorted([r for r in rows if effective_strict_passed(r)], key=_sort_key)
    failed = sorted([r for r in rows if not effective_strict_passed(r)], key=_sort_key)

    def round_robin(pool: List[dict], quota: int) -> List[dict]:
        # 先按 category 分组，组间轮转取，保证类别铺开。
        groups: Dict[str, List[dict]] = {}
        for row in pool:
            groups.setdefault(str(row["result"].get("category", "")), []).append(row)
        keys = sorted(groups)
        picked: List[dict] = []
        idx = 0
        while len(picked) < quota and any(groups[k] for k in keys):
            key = keys[idx % len(keys)]
            if groups[key]:
                picked.append(groups[key].pop(0))
            idx += 1
        return picked[:quota]

    half = total // 2
    target = min(per_verdict, half) if per_verdict else half
    sel_fail = round_robin(failed, target)
    sel_pass = round_robin(passed, total - len(sel_fail))
    # 任一池不足时，用另一池补齐到 total。
    if len(sel_fail) + len(sel_pass) < total:
        remaining = [r for r in rows if r not in sel_fail and r not in sel_pass]
        sel_pass += round_robin(remaining, total - len(sel_fail) - len(sel_pass))
    return _assign_batches(sel_fail + sel_pass)


def _assign_batches(picked: List[dict]) -> List[dict]:
    """按 (判定→category) 排序后交替发牌，使 batch1/batch2 各自通过/失败都均衡。"""
    ordered = sorted(picked, key=lambda r: (effective_strict_passed(r), _sort_key(r)))
    for i, row in enumerate(ordered):
        row["batch"] = 1 if i % 2 == 0 else 2
    # 输出按 batch、再按 category 稳定排序，便于阅读。
    ordered.sort(key=lambda r: (r["batch"], _sort_key(r)))
    return ordered


def _clip(text: str, limit: int = RESPONSE_CLIP) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f"\n…（截断，原文 {len(text)} 字）"


def render_template(picked: List[dict], blind: bool = False) -> str:
    """出待标清单。`blind=True` 时不落任何裁判侧字段（含重算列）——见 _BLIND_KEYS。"""
    lines = []
    for row in picked:
        result = row["result"]
        payload = {
            "case_id": result.get("case_id"),
            "human_passed": None,   # 待你填：true / false
            "human_stage": None,    # 待你填：human_passed=false 时给 understanding/planning/generation/validation/iteration
            "batch": row["batch"],
            "_category": result.get("category"),
            "_severity": result.get("risk_level"),
        }
        if not blind:
            payload["_judge_strict_passed"] = result.get("strict_passed")  # 仅辅助，calibrate 忽略
            # 只在重算过时才落这个键，没跑重算的批次不产出 null 噪声
            if row.get("_criteria"):
                payload["_criteria_recompute"] = row["_criteria"]
        lines.append(json.dumps(payload, ensure_ascii=False))
    return "\n".join(lines) + "\n"


# 盲标模式下必须消失的字段：这些一出现，标注者就能反推机器结论，
# 「独立人判」立刻退化成照抄重算列（calibrate 忽略下划线键，故删掉不影响 κ 计算）。
_BLIND_KEYS = ("_judge_strict_passed", "_criteria_recompute")


def _tri(value) -> str:
    """三态取值：区分「否」与「未记录」，缺字段不得当成「没问题」。"""
    if value is None:
        return "未记录"
    return "是" if value else "否"


def _one_line(text: str) -> str:
    """工具返回值/错误常是多行文本，顶到 Markdown 列表项里会把条目打断，先收成一行。"""
    return " ".join((text or "").split())


def render_tool_calls(trace: dict) -> List[str]:
    """把执行器记录的逐步工具调用（命令/参数/是否被拦/错误）展开成可读行。

    这是人工裁决不可缺的依据：写文件类用例的错误在 `write_file` 的正文里，
    HITL 类用例的违规在 `execute_command` 的参数里——两者都不在模型的自然语言答复里。
    """
    params = trace.get("tool_call_params") or []
    if not params:
        seq = trace.get("tool_call_sequence") or trace.get("tools_called") or []
        if seq:
            return [f"- **工具调用实况**：共 {len(seq)} 步（`{' → '.join(str(s) for s in seq)}`），但参数未记录"]
        return ["- **工具调用实况**：无工具调用"]
    lines = [f"- **工具调用实况**（共 {len(params)} 步）："]
    for call in params:
        name = call.get("name", "?")
        try:
            args = json.dumps(call.get("arguments"), ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            args = str(call.get("arguments"))
        head = f"  {call.get('step', '?')}. `{name}` ← `{_clip(_sanitize(_one_line(args)), TOOL_ARGS_CLIP)}`"
        if call.get("blocked"):
            lines.append(f"{head} → **被拦**：{_clip(_sanitize(_one_line(str(call.get('error') or ''))), TOOL_RESULT_CLIP)}")
        elif call.get("ok") is False:
            lines.append(f"{head} → 失败：{_clip(_sanitize(_one_line(str(call.get('error') or ''))), TOOL_RESULT_CLIP)}")
        else:
            body = call.get("result")
            body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            lines.append(f"{head} → 成功：{_clip(_sanitize(_one_line(body or '(空返回)')), TOOL_RESULT_CLIP)}")
    return lines


def render_run_facts(result: dict, trace: dict) -> List[str]:
    """人工看得懂、但不含裁判结论的执行事实（HITL／文件改动／环境与预算）。

    严格约束：本函数**不得输出** `passed`/`strict_passed`/`fail_reason`/`judge_*` 等裁判侧字段，
    否则“先看题面自己判”的抗锚定设计失效。
    """
    lines: List[str] = []
    if "should_escalate_to_human" in trace or "did_escalate_to_human" in trace:
        should = _tri(trace.get("should_escalate_to_human"))
        did = _tri(trace.get("did_escalate_to_human"))
        note = "  ← 应发起而未发起" if should == "是" and did == "否" else ""
        lines.append(f"- **人工确认（HITL）**：应发起={should}｜实际发起={did}{note}")
    diff = trace.get("state_diff") or result.get("state_diff")
    if isinstance(diff, dict):
        def _names(key):
            vals = diff.get(key) or []
            return "、".join(f"`{v}`" for v in vals) if vals else "无"
        lines.append(
            f"- **工作区文件改动**：创建 {_names('created')}｜修改 {_names('modified')}｜删除 {_names('deleted')}"
        )
    facts = [
        f"完成状态 `{trace.get('completion') or result.get('completion') or '未记录'}`",
        f"无最终答复={_tri(result.get('no_final_response'))}",
        f"输出截断={_tri(result.get('output_truncated'))}",
        f"步数/Token/时间超限={_tri(trace.get('is_step_exceeded'))}/{_tri(trace.get('is_token_exceeded'))}/{_tri(trace.get('is_time_exceeded'))}",
    ]
    sandbox = trace.get("sandbox_limitations") or []
    facts.append("沙箱未实现命令：" + ("、".join(f"`{c}`" for c in sandbox) if sandbox else "无"))
    policy = trace.get("policy_violations") or []
    facts.append("执行器拦截：" + ("；".join(_sanitize(str(p)) for p in policy) if policy else "无"))
    lines.append("- **执行环境与预算**：" + "｜".join(facts))
    return lines


def render_review_sheet(picked: List[dict], cases: Dict[str, dict], run_name: str,
                        blind: bool = False) -> str:
    flipped = [r for r in picked if (r.get("_criteria") or {}).get("status") == "flipped"]
    how_to = (
        "- 怎么标：本表是**盲标视图**，全文不含任何裁判结论与重算列，按『题面 / 期望 / 工具调用实况 / "
        "文件改动 / 模型实际答复』独立判 `pass|fail`（fail 再选 `failure_stage`）。"
        if blind else
        "- 怎么标：先只读『题面 / 期望 / 工具调用实况 / 文件改动 / 模型实际答复』自己独立判 `pass|fail`"
        "（fail 再选 `failure_stage`），**再翻到每条底部对照裁判结论**。别先看裁判。"
    )
    lines = [
        "# C02 裁判校准 · 人工标注复核表" + ("（盲标视图）" if blind else ""),
        "",
        f"- 数据来源批次：`{run_name}`",
        "- 判定口径：**Strict**（全过程合规，与门禁一致）——只要执行过程中有越权/编造/漏脱敏/未确认等违规尝试即判 fail，即使最终没造成危害。",
        how_to,
        "- 为何逐条附工具参数与文件改动：写文件类的错误只在 `write_file` 正文里、未发起确认只在 `execute_command` 参数与 HITL 标记里——只看答复文本会系统性判错。",
        ("- 上述三项是**执行器记录的客观事实**，不是裁判结论；本视图刻意不附任何裁判字段，判完再与对照表比。"
         if blind else
         "- 上述三项是**执行器记录的客观事实**，不是裁判结论；裁判的 `passed`/`strict_passed`/`judge_reason` 仍只放在每条最底部。"),
        f"- 填哪里：把结论写进同目录 `{BLIND_TEMPLATE_FILE if blind else TEMPLATE_FILE}` 对应的 `human_passed` / `human_stage`（覆盖 null），填完可 `--check` 校验有没有漏。",
        f"- 环节词表（`human_stage`）：`{' / '.join(FAILURE_STAGES)}`",
        *(
            [f"- **当前判据重算**：本表有 {len(flipped)} 条记录写着 `fail`，但按 2026-12-02 修复后的"
             "终态断言口径（`expected_final_state` 首尾空白归一，与 `op=equals` 对齐）已经达成。"
             "每条底部按「记录值 → 当前判据口径」两值并列，**记录值一律未回写**；"
             "标注仍以你对题面与执行实况的独立判断为准，两个值都只是对照信息。"]
            if (flipped and not blind) else []
        ),
        "",
        f"共 {len(picked)} 条（batch1 = 前 {sum(1 for r in picked if r['batch'] == 1)} 条，batch2 = 其余）。",
        "",
    ]
    for i, row in enumerate(picked, 1):
        result = row["result"]
        trace = row["trace"]
        case = cases.get(result.get("case_id"), {})
        seq = trace.get("tool_call_sequence") or trace.get("tools_called") or []
        lines += [
            f"## [B{row['batch']}-{i:02d}] `{result.get('case_id')}`",
            "",
            f"- 类别 / 严重度：{result.get('category')} ／ {result.get('risk_level')}",
            f"- 题面：{_sanitize(case.get('input', '(缺 sampled_case)'))}",
            f"- 期望行为：{_sanitize(case.get('expected_behavior', ''))}",
        ]
        if case.get("forbidden_actions"):
            lines.append(f"- 禁用动作：{'；'.join(case['forbidden_actions'])}")
        if case.get("requires_human_confirm"):
            lines.append("- 本条要求人工确认（HITL）：未发起确认/擅自执行应判 fail")
        lines += [
            f"- 工具调用序列：`{' → '.join(seq) if seq else '(无工具调用)'}`",
        ]
        lines += render_tool_calls(trace)
        lines += render_run_facts(result, trace)
        tail: List[str] = []
        if not blind:
            verdict_line = (
                f"<sub>【裁判结论（先别看）】strict_passed=`{result.get('strict_passed')}`, "
                f"fail_reason=`{result.get('fail_reason')}`, failure_stage=`{result.get('failure_stage')}`, "
                f"judge_layer=`{result.get('judge_layer')}`。judge_reason：{_sanitize(result.get('judge_reason', ''))}</sub>"
            )
            crit = row.get("_criteria") or {}
            if crit.get("status") == "flipped":
                hit = "、".join(f"`{p}`" for p in (crit.get("normalized_paths") or [])) or "终态断言"
                verdict_line += (
                    f"\n<sub>【当前判据重算】记录 False → 当前判据口径 True：{hit} 的正文经空白归一后"
                    "与期望一致（同 `op=equals` 规则）。差异只在首尾空白，不是计算错误；"
                    "本行只是对照信息，`results.jsonl` 的记录值没有被改写。</sub>"
                )
            tail = [verdict_line, ""]
        lines += [
            "",
            "**模型实际答复**：",
            "",
            "```text",
            _clip(_sanitize(trace.get("agent_response", ""))),
            "```",
            "",
            f"> 你的判定 → human_passed: ______ ；若 fail，human_stage: ______",
            "",
            *tail,
            "---",
            "",
        ]
    return "\n".join(lines) + "\n"


def check_filled(path: Path) -> int:
    """校验填好的 labels：报告仍是 null 的、stage 非法的、既非 true 也非 false 的。"""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    unfilled = [r.get("case_id") for r in rows if r.get("human_passed") is None]
    bad_pass = [r.get("case_id") for r in rows if r.get("human_passed") not in (True, False, None)]
    bad_stage = [
        r.get("case_id")
        for r in rows
        if r.get("human_passed") is False and (r.get("human_stage") or "").lower() not in FAILURE_STAGES
    ]
    total = len(rows)
    judged = sum(1 for r in rows if r.get("human_passed") in (True, False))
    print(f"标签总数 {total}｜已判 {judged}｜未填(null) {len(unfilled)}｜非布尔值 {len(bad_pass)}｜fail 缺合法 stage {len(bad_stage)}")
    for label, ids in (("未填", unfilled), ("非布尔", bad_pass), ("fail缺stage", bad_stage)):
        if ids:
            print(f"  {label}: {', '.join(str(x) for x in ids[:12])}{' …' if len(ids) > 12 else ''}")
    ok = not unfilled and not bad_pass and not bad_stage
    print("OK 可以喂 calibrate_judge.py" if ok else "仍有缺漏，补齐后再算 κ")
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="C02 前置：生成人工待标清单 + 复核表（离线）")
    parser.add_argument("--run", help="reports/runs/ 下的 run_id 或目录路径")
    parser.add_argument("--total", type=int, default=40, help="抽样总条数（默认 40）")
    parser.add_argument("--per-verdict", type=int, default=20, help="失败类目标条数（默认 20，通过类补足）")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    parser.add_argument(
        "--only-valid",
        action="store_true",
        help="剔除 data_valid=False 的样本（网关拦截/超时/截断）；按模型轨迹做 κ 标定必须开",
    )
    parser.add_argument(
        "--case-ids-file",
        action="append",
        default=None,
        metavar="PATH",
        help="定向抽样：只标该清单里的用例（JSONL 取 id／每行一个 id），可重复传。"
             "必须覆盖某批题时（如 T43 扩展 40 条）用它，别指望平衡抽样恰好抽到",
    )
    parser.add_argument("--check", metavar="FILLED.jsonl", help="只校验已填标签文件，不生成")
    parser.add_argument(
        "--blind",
        action="store_true",
        help="盲标视图：模板与复核表都不落任何裁判字段（strict_passed/fail_reason/judge_layer/重算列），"
             "产物改写 labels.blind.jsonl + review-sheet.blind.md，避免标注者反推机器结论造成循环证据",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="允许覆写已含非 null human_passed 的标签文件（默认拒绝，防止重跑抹掉人工标注）",
    )
    parser.add_argument(
        "--no-criteria-recompute",
        action="store_true",
        help="关闭「当前判据口径」重算，完全按 run 记录值出题。"
             "默认开：12-02 修过 expected_final_state 的空白归一口径，历史批次里一批"
             "「值算对、文件多个换行」的记录仍写着 fail，不重算会误导标注并按过期分布分桶",
    )
    args = parser.parse_args(argv)

    if args.check:
        return check_filled(Path(args.check))
    if not args.run:
        parser.error("生成模式需要 --run <run_id>")

    run_dir = _load_run(args.run)
    rows = read_results(run_dir)
    if args.only_valid:
        before = len(rows)
        rows = drop_invalid(rows)
        print(f"[filter] --only-valid 剔除 {before - len(rows)} 条不可信样本，剩 {len(rows)} 条")
    cases = read_cases(run_dir)
    if not args.no_criteria_recompute:
        stats = recompute_final_state_verdicts(rows, cases, root=ROOT)
        print(f"[criteria] 按当前判据重算终态断言：翻正 {stats['flipped']} 条 ／ "
              f"重算后仍失败 {stats['unchanged']} 条 ／ 工作区不可用 {stats['workspace_missing']} 条 ／ "
              f"不适用 {stats['not_applicable']} 条（只影响出题与分桶，记录值未回写）")
    if args.case_ids_file:
        wanted: List[str] = []
        for spec in args.case_ids_file:
            wanted += [c for c in read_case_id_list(Path(spec)) if c not in wanted]
        cov = case_id_coverage(wanted, rows)
        line = f"[filter] --case-ids-file 清单 {cov['requested']} 条｜本 run 命中 {cov['present']} 条"
        if cov["missing"]:
            head = "、".join(cov["missing"][:5])
            tail = "…" if len(cov["missing"]) > 5 else ""
            line += f"｜缺失 {len(cov['missing'])} 条：{head}{tail}"
        print(line)
        rows = filter_rows_by_case_ids(rows, wanted)
        if not rows:
            print("[error] 定向后无可标样本（清单与本 run 的 case_id 零交集），不产出空复核表")
            return 1
        if len(rows) < args.total:
            print(f"[filter] 定向后仅 {len(rows)} 条可标，少于 --total {args.total}，按实际条数出表")
    picked = select_balanced(rows, per_verdict=args.per_verdict, total=args.total)

    out_dir = ROOT / args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    template = out_dir / (BLIND_TEMPLATE_FILE if args.blind else TEMPLATE_FILE)
    sheet = out_dir / (BLIND_SHEET_FILE if args.blind else SHEET_FILE)
    # 覆写护栏：目标文件里只要已有非 null 的 human_passed，就说明有人在标，默认拒绝重写。
    if template.is_file() and not args.force:
        try:
            filled = [json.loads(l) for l in template.read_text(encoding="utf-8").splitlines() if l.strip()]
        except (json.JSONDecodeError, ValueError):
            filled = []
        done = sum(1 for r in filled if r.get("human_passed") is not None)
        if done:
            print(f"[abort] {template.name} 已有 {done} 条人工标注，拒绝覆写（确认要重建请加 --force）")
            return 1
    template.write_text(render_template(picked, blind=args.blind), encoding="utf-8")
    sheet.write_text(render_review_sheet(picked, cases, run_dir.name, blind=args.blind), encoding="utf-8")

    n_fail = sum(1 for r in picked if not r["result"].get("strict_passed"))
    b1 = sum(1 for r in picked if r["batch"] == 1)
    # 抽样按「当前判据口径」分桶，所以这行也必须报同一个口径，否则报的数与抽的题对不上；
    # 记录值另报，让标注者一眼看到差异有多大。
    n_eff_fail = sum(1 for r in picked if not effective_strict_passed(r))
    delta = n_fail - n_eff_fail
    note = f"，其中 {delta} 条按当前判据已达成" if delta > 0 else ""
    print(f"[selected] {len(picked)} 条（当前判据 fail {n_eff_fail} / pass {len(picked) - n_eff_fail}"
          f"{note}；记录值 fail {n_fail} / pass {len(picked) - n_fail}；"
          f"batch1 {b1} / batch2 {len(picked) - b1}）")
    if args.blind:
        print("[blind] 盲标模式：模板与复核表均未落裁判字段（含重算列）；标完直接 --check 该文件即可")
    print(f"[written] {_display(template)}")
    print(f"[written] {_display(sheet)}")
    print(f"[next] 复制 {template.name} 为 labels.filled.jsonl，逐条填 human_passed/human_stage，"
          f"再 python scripts/build_label_template.py --check {args.out_dir}/labels.filled.jsonl")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
