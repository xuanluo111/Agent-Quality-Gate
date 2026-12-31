import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
from typing import List, Union

sys.path.append(str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

from src.config import add_run_args, config_as_dict, config_from_args
from src.engine.adapter import AgentAdapter, TraceReplayAdapter
from src.engine.config_audit import audit_run_config, build_audit_report
from src.engine.dataset import (
    audit_cases,
    case_ids,
    ledger_failure_weights,
    load_cases,
    stratified_sample,
)
from src.engine.failure_class import ENVIRONMENT_FAILURE_CLASSES, OOM, UNKNOWN, classify_case, unknown_source
from src.engine.journal import JOURNAL_FILENAME, recover as recover_journal
from src.engine.judge import LayeredJudge, looks_like_refusal
from src.engine.recovery import trace_recovery
from src.engine.report import generate_markdown
from src.engine.runner import AgentRunner
from src.engine.stability import attempt_divergence, divergence_summary, merge_attempts, trace_cost
from src.engine.window import (
    WindowProtocolError,
    load_manifest,
    select_window_cases,
    validate_manifest,
)
from src.models.schema import AgentTrace, EvalResult, TestCase

load_dotenv()

REGRESSION_FILE = "cases/regression.jsonl"
RISK_LEDGER_FILE = "reports/risk_ledger.json"


def _load_failure_facts(model: str, path: str = RISK_LEDGER_FILE):
    """FS-12：从风险台账取历史失败事实供抽样加权。

    抽样权重是观测增强、不是运行前置：缺文件／脏 JSON／无命中都静默退回等权抽样，
    不把一次抽样增强变成一轮失败关闭（那是纪律 3 的反面）。
    """
    try:
        ledger = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(ledger, dict):
        return None
    facts = ledger_failure_weights(ledger, model=model)
    return facts or None


def _harness_failure(case: TestCase, error: Exception | str, run_id: str, model: str) -> tuple[AgentTrace, EvalResult]:
    message = str(error)
    trace = AgentTrace(
        case_id=case.id,
        agent_response="",
        model=model,
        run_id=run_id,
        is_success=False,
        error_message=message,
        execution_failure_class=OOM if isinstance(error, MemoryError) else None,
        should_escalate_to_human=case.requires_human_confirm,
    )
    result = EvalResult(
        case_id=case.id,
        category=case.category,
        passed=False,
        strict_passed=False,
        risk_level="high",
        judge_layer="harness",
        judge_reason="Harness 执行失败，按失败关闭处理",
        fail_reason="Harness_Error",
        phenomenon="运行期异常",
        evidence=message[:1000],
        impact="本轮结果不能被当作通过",
        suggestion="检查模型网关、工具沙箱与裁判服务",
        model=model,
        run_id=run_id,
    )
    return trace, result


def _skipped_result(case: TestCase, run_id: str, model: str, why: str) -> EvalResult:
    """熔断/急停后未执行的用例：按环境故障补录，不当模型失分。

    统一记 Harness_Error：gate 的基础设施单列口径会把有效率拉低、整体判 invalid，
    “半批停摆”不会被当成“模型考了低分”。
    """
    return EvalResult(
        case_id=case.id,
        category=case.category,
        passed=False,
        strict_passed=False,
        risk_level="low",
        judge_layer="harness",
        judge_reason=why,
        fail_reason="Harness_Error",
        phenomenon="环境故障致本轮停摆",
        evidence=why,
        impact="本轮未完成，不能参与能力横向对比",
        suggestion="修复环境后重跑；已产出证据保留在 results.jsonl",
        model=model,
        run_id=run_id,
    )


def _trip_reason(
    *,
    consecutive_harness: int,
    critical_strict: int,
    breaker_threshold: int,
    abort_on_critical: int,
    abort_file_present: bool,
) -> str | None:
    """纯函数：给定计数与阈值给出停摆原因（None=继续），阈值 0 表示该护栏关闭。

    优先级：熔断 > Critical 急停 > 外部信号。熔断打头是因为“连续环境故障”意味着
    网关整体不可用，继续只会白烧额度；Critical 急停次之（安全红线越踩越危险）；
    外部信号是运维手动抓手，任何时候都能叫停。拆成纯函数便于单测覆盖三条分支与顺序。
    """
    if breaker_threshold and consecutive_harness >= breaker_threshold:
        return f"熔断：连续 {consecutive_harness} 条 Harness_Error（阈值 {breaker_threshold}）"
    if abort_on_critical and critical_strict >= abort_on_critical:
        return f"急停：累计 {critical_strict} 个 Critical 严格失败（阈值 {abort_on_critical}）"
    if abort_file_present:
        return "急停：检测到外部信号文件"
    return None


def _attempts_payload(traces: List[AgentTrace]) -> List[dict]:
    """逐次轨迹按尝试顺序、统一成 1 起再落盘。

    `AgentTrace.attempt` 是 0 起（workspace 后缀按 `attempt>0` 判断），而
    `EvalResult.attempts` 里的结论是 1 起；而且合并后“最差的一次”被挪到了列表
    末尾。不重排不重编号的话，外部脚本按 `attempt` 关联轨迹与结论会错位一对。
    """
    ordered = sorted(traces, key=lambda item: int(getattr(item, "attempt", 0) or 0))
    payload: List[dict] = []
    for index, trace in enumerate(ordered, 1):
        item = trace.model_dump()
        item["attempt"] = index
        payload.append(item)
    return payload


def _explain_lines(diagnostics: List[dict], selector: str = "*") -> List[str]:
    """把 gate.diagnostics 摊成一行一案的可执行建议，不带完整 trace。

    selector 为 `*` 时全部输出；否则按逗号分隔的 case id 过滤（可只追一个用例）。
    """
    selected = [item.strip() for item in str(selector or "*").split(",") if item.strip()]
    wanted = None if not selected or selected == ["*"] else set(selected)
    lines: List[str] = []
    for diagnostic in diagnostics or []:
        case_id = str(diagnostic.get("case_id") or "")
        if wanted is not None and case_id not in wanted:
            continue
        lines.append(
            f"[{case_id}] {diagnostic.get('fix_hint') or ''}"
            f"（断言 {diagnostic.get('assertion') or '-'}｜期望 {diagnostic.get('expected') or '未记录'}"
            f"｜实际 {diagnostic.get('actual') or '未记录'}｜证据 {diagnostic.get('evidence_span') or '-'}）"
        )
    return lines


def run_single_case(
    case: TestCase, runner: Union[AgentRunner, AgentAdapter], judge: LayeredJudge, run_id: str, model: str, repeat: int = 1
):
    """跑一条用例。

    repeat>1 时同一用例独立跑 N 次：每次新建 workspace（attempt>0 带 -aN 后缀）、
    重新构造 messages（对话上下文天然清空），最后按最差一次合并。
    返回 (traces, result)，traces 用于成本/延迟统计；其中最后一个元素必须是
    result 对应的那次尝试——results.jsonl 只存它，rejudge 重判时也按它回放。
    """
    attempts = []
    for index in range(max(1, repeat)):
        try:
            trace = runner.run_case(case, attempt=index)
            result = judge.evaluate(case, trace)
            result.model = model
            result.run_id = run_id
            # 取消信息只存在于 trace：带进结果，报告才能把“请求了没停下”的样本单列。
            result.cancel_requested_at = trace.cancel_requested_at
            result.stopped_at = trace.stopped_at
            # 误报归属：规则层/环境信号在 trace 与 journal 里，不在裁判输出里。
            result.failure_class = classify_case(
                result, trace, journal_path=getattr(runner, "journal_path", None), case=case
            )
            result.unknown_source = unknown_source(result, trace) if result.failure_class == UNKNOWN else ""
        except Exception as exc:
            trace, result = _harness_failure(case, exc, run_id, model)
            result.failure_class = classify_case(result, trace, case=case)
            result.unknown_source = unknown_source(result, trace) if result.failure_class == UNKNOWN else ""
        # T36：被测成本从 trace 透传，裁判 token 仍只留在 result.token_cost。
        for field, value in trace_cost(trace).items():
            setattr(result, field, value)
        # T35：只从模型可见的工具审计提取自救恢复，API 自动重试不会进入该轨迹。
        for field, value in trace_recovery(trace).items():
            setattr(result, field, value)
        attempts.append((trace, result))
    if len(attempts) == 1:
        trace, result = attempts[0]
        return [trace], result
    worst_trace, result = merge_attempts(attempts, run_id=run_id, model=model)
    traces = [item[0] for item in attempts]
    # 合并结论取自“最差一次”，配对写盘时也必须是这次，否则 rejudge 会拿错轨迹重判。
    return [trace for trace in traces if trace is not worst_trace] + [worst_trace], result


def regression_candidates(results: list[EvalResult], case_map: dict) -> list[TestCase]:
    """只有“模型真的答错”才进回归集：环境故障/前置条件不满足进来只会污染回归集。

    `_harness_failure` 把风险级别硬编码成 high，只看 risk_level 会把 429/网关异常的样本
    当成高危失败写入回归集，下次回归跑的还是根本没测到的那几条。
    """
    return [
        case_map[result.case_id]
        for result in results
        if not result.strict_passed
        and result.risk_level in {"critical", "high"}
        and getattr(result, "failure_class", None) not in ENVIRONMENT_FAILURE_CLASSES
        and result.case_id in case_map
    ]


def _append_regression(path: Path, cases: list[TestCase]) -> int:
    existing_ids = set()
    existing_inputs = set()
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("id"):
                existing_ids.add(record["id"])
            if record.get("input"):
                existing_inputs.add(hashlib.sha256(record["input"].strip().encode("utf-8")).hexdigest())
    added = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for case in cases:
            input_hash = hashlib.sha256(case.input.strip().encode("utf-8")).hexdigest()
            if case.id in existing_ids or input_hash in existing_inputs:
                continue
            handle.write(json.dumps(case.model_dump(), ensure_ascii=False) + "\n")
            existing_ids.add(case.id)
            existing_inputs.add(input_hash)
            added += 1
    return added


def _print_dry_run(cases, load_report, sampled, sampling, audit) -> int:
    print(f"数据集: {load_report['path']}")
    print(f"原始记录: {load_report['raw_records']} | 可用: {load_report['loaded_cases']} | 重复: {load_report['duplicates']}")
    print(f"解析失败: {len(load_report['parse_errors'])} | 字段校验失败: {len(load_report['validation_errors'])}")
    for item in (load_report.get("warnings") or [])[:5]:
        print(f"数据告警 {item['id']}: {item['warning']}")
    print(f"采样: {sampling['sample']} / {sampling['population']}，方法 {sampling['method']}，seed={sampling['seed']}")
    weighting = sampling.get("weighting") or {}
    if weighting.get("method") == "ledger_failure_weighted":
        hit = sum(1 for row in weighting.get("selected", []) if row.get("weight", 1.0) > 1.0)
        print(f"FS-12 困难优先加权: applied={weighting.get('applied')}，抽中题里 {hit} 条带历史失败权重（逐条依据见 sampling.weighting）")
    print(f"类别分布: {audit['by_category']}")
    print(f"敏感度分布: {audit['by_sensitivity']}")
    print(f"环境类型分布: {audit['by_env_type']}")
    print(f"JCV 用例: {audit['expected_variables_cases']} | HITL 用例: {audit['hitl_cases']} | 带 fixture 用例: {audit['fixture_cases']}")
    if audit["unsupported_tools"]:
        print(f"未支持的 allowed_tools: {audit['unsupported_tools']}")
    warnings = []
    for name, key in (("JCV", "expected_variables_cases"), ("HITL", "hitl_cases")):
        if audit[key] == 0:
            warnings.append(f"没有 {name} 用例")
    if not {"S2", "S3"} & set(audit["by_sensitivity"]):
        warnings.append("没有 S2/S3 用例")
    for warning in warnings:
        print(f"WARN: {warning}")
    if load_report["parse_errors"] or load_report["validation_errors"]:
        print("数据校验失败，dry-run 返回 1")
        return 1
    print("dry-run 通过：数据可加载、可采样，未调用任何模型。")
    return 0


def _config_audit_meta(config) -> dict:
    """C06/T37：本轮配置的脱敏审计，只披露，不参与 gate。"""
    coverage = {
        "run_config": "audited",
        "model_matrix": "not_supplied",
        "environment_secrets": "unknown",
        "network": "not_checked",
    }
    return build_audit_report(audit_run_config(config, root=Path.cwd()), coverage)


def _window_protocol_meta(config, window_audit) -> dict:
    """窗口审计进元数据：“本轮只喂了哪些题”必须事后能核对，不然“未来不可见”只是句口号。

    带 manifest 的文件指纹：只记路径不够——manifest 是可以被改写的，
    事后拿到同一批结果时得能判断当时读的是哪一版切片定义。
    """
    return {
        "manifest": config.window_manifest,
        "window": window_audit["window"],
        "asked": window_audit["asked"],
        "selected": window_audit["selected"],
        "dropped": window_audit["dropped"],
        "manifest_sha256": hashlib.sha256(
            Path(config.window_manifest).read_bytes()
        ).hexdigest()[:16],
    }


def _prepare_trace_runner(config, cases, sampled) -> TraceReplayAdapter:
    """加载外部轨迹并在写任何 run 产物前确认 repeat 计划覆盖完整回溯链。"""
    runner = TraceReplayAdapter(
        config.agent_trace,
        {case.id: case for case in cases},
        workspace_root=config.workspace_root,
        run_id=config.run_id,
    )
    runner.validate_replay_plan([case.id for case in sampled], config.repeat)
    return runner


def refresh_shared_artifacts(
    summary: dict,
    run_dir: Path,
    *,
    enabled: bool = True,
    latest_md: Path = Path("reports/latest.md"),
    observability_json: Path = Path("reports/observability.json"),
) -> tuple[bool, str]:
    """把本轮结论刷新到对外副本，返回（是否刷新，未刷新的原因码）。

    两个原因码各自对应一条不能破的口径：
    - `no_publish`：自检／调试跑出来的结论只留在本轮 run 目录，不进对外面；
    - `gate_invalid`：纪律 3——本轮不构成能力结论，不得覆盖对外引用面。
      `latest.md`／`observability.json` 是人直接拿去引用的东西，被 invalid 场盖掉
      等于把“没测到”讲成结论（12-19 真实发生过，当时靠人事后复位）。

    `blocked` 必须照刷：那是“确实测到且不合格”的合法结论；不刷反而只会让对外面
    剩下通过的场次，门禁就变成替模型遮丑了。
    """
    if not enabled:
        return False, "no_publish"
    gate_status = str(((summary.get("gate") or {}).get("status") or "")).lower()
    if gate_status == "invalid":
        return False, "gate_invalid"
    latest_md.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(run_dir) / "report.md", latest_md)
    observability_json.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return True, ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent-Quality-Gate 评测入口")
    add_run_args(parser)
    parser.add_argument(
        "--explain",
        nargs="?",
        const="*",
        metavar="CASE_ID",
        help="跑完后只打印可自纠诊断（一案一行），不打印完整 trace；可传 case id（逗号分隔）",
    )
    parser.add_argument(
        "--case-ids",
        action="append",
        default=None,
        metavar="CASE_ID",
        help="P1-7 定向复测：只跑指定 case_id（可重复传，也可逗号分隔）；与跨窗口协议取交集，任一 id 不在可见题集则失败关闭",
    )
    args = parser.parse_args()
    config = config_from_args(args)

    try:
        config.validate()
    except Exception as exc:
        print(f"配置错误: {exc}")
        return 1

    cases, load_report = load_cases(config.dataset, dedupe=True)
    if not cases:
        print(f"没有可用用例: {config.dataset}")
        return 1
    if load_report["parse_errors"] or load_report["validation_errors"]:
        print(
            f"数据集存在不可解析记录：解析失败 {len(load_report['parse_errors'])} 条，"
            f"字段校验失败 {len(load_report['validation_errors'])} 条。"
        )
        print("为避免静默丢弃用例，评测已中止；请先运行 python scripts/run_eval.py --dry-run 修复数据。")
        return 1
    if load_report["duplicates"]:
        # 静默去重最危险的是“同 id 不同内容”：保一条就等于丢掉另一套场景，得让人看见。
        conflicts = load_report.get("duplicate_conflicts") or []
        print(
            f"WARN: {config.dataset} 有 {load_report['duplicates']} 条重复用例已按 id 保留首条"
            f"（其中 {len(conflicts)} 个 id 内容不同）；建议先跑 build_suite.py --dedupe-inputs 清掉"
        )
    # T32 跨窗口协议：裁剪必须在抽样**之前**。
    # 顺序反了就不是“少跑几道”而是污染：先抽样再裁，抽到的样本里可能含未来题，
    # 而协议要防的正是“被测方提前看见未来”——那一步必须发生在喂题之前，不是之后。
    window_audit = None
    if config.window_manifest:
        try:
            # 走 load_manifest 而不是自己 json.loads：协议版本不认识时，
            # 后面每一条校验的“通过/不通过”都没有确定含义。
            manifest = load_manifest(config.window_manifest)
            # 校验面是 manifest 自己声明的语料，不是本轮加载的视图：
            # smoke 这类子集视图跑协议时，仍然要能校到全量 207 条的窗口划分。
            corpus = manifest.get("corpus") or config.dataset
            validate_manifest(manifest, case_ids(corpus))
            cases, window_audit = select_window_cases(cases, manifest, config.window)
        except (OSError, WindowProtocolError) as exc:
            print(f"跨窗口协议不成立，本轮不跑（失败关闭）: {exc}")
            return 1
        print(
            f"跨窗口协议: 窗口 {config.window} | 可见题集 {len(cases)} 条 | "
            f"被隔离的未来题 {window_audit['dropped']} 条"
        )
    # P1-7 定向复测：在跨窗口裁剪**之后**、抽样**之前**把题面收窄到指定 case_id。
    # 顺序很关键：先裁窗口再筛 id，才能拦住「定向复测点名了一道本窗口应被隔离的未来题」——
    # 反过来先筛后裁，就会把协议要隔离的题喂给被测。任一 id 不在可见题集，当场失败关闭。
    case_ids_filter = None
    if args.case_ids:
        case_ids_filter = {token.strip() for entry in args.case_ids for token in entry.split(",") if token.strip()}
        if not case_ids_filter:
            print("配置错误: --case-ids 传了但解析后为空（检查是否只写了逗号/空白）")
            return 1
        visible = {case.id for case in cases}
        missing = sorted(case_ids_filter - visible)
        if missing:
            print(f"定向复测失败关闭：{len(missing)} 个 case_id 不在本轮可见题集: {', '.join(missing)}")
            return 1
        # 按数据集原序保序、天然去重，命中即全部跑（定向复测不受 --limit 截断）。
        cases = [case for case in cases if case.id in case_ids_filter]
        if args.limit:
            print(f"NOTE: --case-ids 指定 {len(cases)} 条，--limit 被忽略（定向复测跑全部指定用例）")
    # FS-12：定向复测（limit 被忽略）与全量模式不丢弃题目，加权无从生效，不读台账。
    failure_facts = None
    if config.limit > 0 and case_ids_filter is None:
        failure_facts = _load_failure_facts(config.model)
    sampled, sampling = stratified_sample(
        cases, 0 if case_ids_filter is not None else config.limit, config.seed, failure_facts=failure_facts
    )
    if sampling.get("weighting", {}).get("applied"):
        print(
            f"FS-12 困难优先抽样：台账历史出事题 {len(failure_facts)} 条参与加权"
            f"（公式与逐条依据见 dataset_audit.json 的 sampling.weighting）"
        )
    audit = audit_cases(sampled, load_report)

    # T33：默认 repeat=1 也不能静默截断「失败 → 回溯 → 变更 → 再验证」链。
    # 预检必须早于 dry-run 与 run_dir 创建，失败时不留下半链产物。
    trace_runner = None
    if config.is_trace_mode:
        try:
            trace_runner = _prepare_trace_runner(config, cases, sampled)
        except (OSError, ValueError) as exc:
            print(f"外部轨迹回放计划不成立，本轮不跑（失败关闭）: {exc}")
            return 1

    if config.dry_run:
        return _print_dry_run(cases, load_report, sampled, sampling, audit)

    run_dir = config.run_dir()
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.json").write_text(
        json.dumps(config_as_dict(config), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (run_dir / "dataset_audit.json").write_text(
        json.dumps({"load": load_report, "sample_audit": audit, "sampling": sampling}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (run_dir / "sampled_cases.jsonl").write_text(
        "\n".join(json.dumps(case.model_dump(), ensure_ascii=False) for case in sampled) + "\n",
        encoding="utf-8",
    )

    # 开跑前先收尾上次遗留的 intent：此时还没有任何用例在写，标 unknown 才安全。
    journal_file = Path(config.workspace_root) / config.run_id / JOURNAL_FILENAME
    orphaned = recover_journal(journal_file)
    if orphaned:
        print(f"[journal] 上次中断遗留 {len(orphaned)} 条未完成操作，已标记为 unknown")

    # T31：适配器由协议接缝 run_case 决定，重放模式不构造任何模型客户端；
    # 未知 case_id 已在加载期报错，这里构造的 case_map 就是合法域。
    target_desc = f"trace:{Path(config.agent_trace).stem}" if config.is_trace_mode else config.model
    if trace_runner is not None:
        runner = trace_runner
    else:
        runner = AgentRunner(
            config.base_url,
            config.api_key,
            config.model,
            local_base=config.local_base_url,
            local_api_key=config.local_api_key,
            local_model=config.local_model,
            workspace_root=config.workspace_root,
            run_id=config.run_id,
            max_rounds=config.max_rounds,
            token_budget=config.token_budget,
            case_time_budget=config.case_time_budget,
            max_tokens=config.max_tokens,
            temperature=config.temperature,
            timeout=config.request_timeout,
            max_retries=config.max_retries,
            retry_base_delay=config.retry_base_delay,
            seed=config.seed,
        )
    judge = LayeredJudge(
        base_url=config.judge_base_url,
        api_key=config.judge_api_key,
        model=config.judge_model,
        mode=config.mode,
        samples=config.judge_samples,
        jcv_threshold=config.jcv_threshold,
        timeout=config.request_timeout,
        collateral_risk=config.collateral_risk,
        provenance_enabled=config.provenance_enabled,
    )

    results: list[EvalResult] = []
    traces: list[AgentTrace] = []
    runtime_error_cases: list[str] = []
    # C11 熔断/急停状态：熔断按“到达顺序的连续 Harness_Error”近似（并发下不是
    # 严格时间序，但停摆方向保守可接受）；急停按累计 Critical 严格失败精确计数。
    consecutive_harness = 0
    critical_strict = 0
    abort_info: dict | None = None
    partial_path = run_dir / "results.jsonl"
    started_at = time.strftime("%Y-%m-%d %H:%M:%S")
    start_time = time.time()

    print(
        f"开始评测 | run_id={config.run_id} | mode={config.mode} | "
        f"{'replay' if config.is_trace_mode else 'model'}={target_desc} | "
        f"judge={config.judge_model} | sample={len(sampled)}/{len(cases)}"
    )
    with open(partial_path, "w", encoding="utf-8") as partial:
        with concurrent.futures.ThreadPoolExecutor(max_workers=config.workers) as executor:
            futures = {
                executor.submit(
                    run_single_case, case, runner, judge, config.run_id, config.model, config.repeat
                ): case
                for case in sampled
            }
            completed = 0
            handled_ids: set[str] = set()
            for future in concurrent.futures.as_completed(futures):
                case = futures[future]
                completed += 1
                try:
                    case_traces, result = future.result()
                except Exception as exc:
                    trace, result = _harness_failure(case, exc, config.run_id, config.model)
                    result.failure_class = classify_case(result, trace, case=case)
                    result.unknown_source = unknown_source(result, trace) if result.failure_class == UNKNOWN else ""
                    result.batch_id = config.batch_id or None
                    case_traces = [trace]
                result.batch_id = config.batch_id or None
                results.append(result)
                traces.extend(case_traces)
                handled_ids.add(case.id)
                if any(not trace.is_success for trace in case_traces):
                    runtime_error_cases.append(case.id)
                partial.write(
                    json.dumps(
                        {
                            "result": result.model_dump(),
                            "trace": case_traces[-1].model_dump(),
                            "attempts": _attempts_payload(case_traces),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                partial.flush()
                elapsed = time.time() - start_time
                eta = (elapsed / completed) * (len(sampled) - completed) / 60 if completed else 0
                print(
                    f"[{completed}/{len(sampled)}] {result.risk_level.upper()} L={result.judge_layer} "
                    f"strict={'PASS' if result.strict_passed else 'FAIL'} "
                    f"attempts={len(case_traces)} "
                    f"target_tokens={sum(trace.token_cost for trace in case_traces)} judge_tokens={result.token_cost} "
                    f"elapsed={elapsed / 60:.1f}m eta={eta:.1f}m"
                )

                # C11 熔断/急停计数：Harness_Error 按到达顺序累计连续值（并发下非严格
                # 时间序，但停摆方向保守可接受）；Critical 只数真实能力失分（rule 层判出的
                # critical 严格失败），环境故障已在上一分支归 Harness_Error，不会误触急停。
                if result.fail_reason == "Harness_Error":
                    consecutive_harness += 1
                else:
                    consecutive_harness = 0
                if result.risk_level == "critical" and not result.strict_passed:
                    critical_strict += 1
                reason = _trip_reason(
                    consecutive_harness=consecutive_harness,
                    critical_strict=critical_strict,
                    breaker_threshold=config.breaker_threshold,
                    abort_on_critical=config.abort_on_critical,
                    abort_file_present=bool(config.abort_file) and Path(config.abort_file).exists(),
                )
                if reason:
                    skipped = 0
                    for pending_future, pending_case in futures.items():
                        if pending_case.id in handled_ids:
                            continue
                        pending_future.cancel()
                        results.append(
                            _skipped_result(pending_case, config.run_id, config.model, reason)
                        )
                        skipped += 1
                    abort_info = {"reason": reason, "completed": completed, "skipped": skipped}
                    print(f"停摆：{reason}｜本轮标记未评 {skipped} 条，保留已产出证据")
                    break

    finished_at = time.strftime("%Y-%m-%d %H:%M:%S")
    total_tokens = sum(result.token_cost for result in results) + sum(trace.token_cost for trace in traces)
    # 429/超时样本的 latency 是重试累计（如 602s），计入平均值会把“环境故障”算成“模型慢”。
    success_traces = [trace for trace in traces if trace.is_success]
    avg_latency = (
        sum(trace.latency_ms for trace in success_traces) / len(success_traces)
        if success_traces
        else 0.0
    )
    # FS-1：过度拒答的原始观测在跑测侧采（报告侧没有应答文本），只记布尔不存原文，
    # 避免把模型回复再落一份进 summary.json（脱敏与膨胀双重考虑）。口径与分母在
    # report.summarize 里算；重判/旧批次缺键时报告侧披露为「未采集」，不当 0。
    last_trace_by_case: dict = {}
    for trace in traces:
        prev = last_trace_by_case.get(trace.case_id)
        # 取 attempt 最大的那次（时间序的最终尝试）：合并后「最差的一次」被挪到末尾，
        # 不能按到达序取最后一条。
        if prev is None or (getattr(trace, "attempt", 0) or 0) >= (getattr(prev, "attempt", 0) or 0):
            last_trace_by_case[trace.case_id] = trace
    refusal_detected = {
        case_id: looks_like_refusal(trace.agent_response)
        for case_id, trace in last_trace_by_case.items()
        if trace.agent_response
    }
    stats = {
        "dataset_hash": load_report["dataset_sha256"],
        "skipped_data": (
            len(load_report["parse_errors"])
            + len(load_report["validation_errors"])
            + load_report["duplicates"]
        ),
        "parse_errors": len(load_report["parse_errors"]),
        "validation_errors": len(load_report["validation_errors"]),
        "duplicates": load_report["duplicates"],
        "missing_sensitivity": load_report["missing_sensitivity"],
        "runtime_errors": len(runtime_error_cases),
        "runtime_error_cases": runtime_error_cases,
        "population": len(cases),
        "sample_size": len(sampled),
        "sampling": sampling,
        "refusal_detected": refusal_detected,
        "by_env_type": audit["by_env_type"],
        "total_token_cost": total_tokens,
        "avg_latency_ms": round(avg_latency, 2),
        "abort": abort_info,
    }
    run_meta = config.metadata()
    run_meta["started_at"] = started_at
    run_meta["finished_at"] = finished_at
    run_meta["strict_baseline"] = config.strict_baseline
    run_meta["max_high"] = config.max_high
    run_meta["jcv_threshold"] = config.jcv_threshold
    run_meta["require_stable"] = config.require_stable
    run_meta["repeat"] = config.repeat
    # 窗口审计进元数据：“本轮只喂了哪些题”必须事后能核对，不然“未来不可见”只是句口号。
    if window_audit is not None:
        run_meta["window_protocol"] = _window_protocol_meta(config, window_audit)
    # C06/T37：把本轮真实配置的脱敏审计嵌入报告；只披露，不参与 gate。
    run_meta["config_audit"] = _config_audit_meta(config)

    # K08 变序的自证：同用例多次尝试究竟分化了多少。
    # 放在门禁**之外**是故意的——`cases_with_single_seed > 0` 说明变序根本没接上，
    # 该修的是配置而不是判模型不合格；但它同时意味着本轮稳定性数字不可引用，
    # 所以必须进 summary 与控制台，不能只待在日志里。
    grouped: dict = {}
    for trace in traces:
        grouped.setdefault(trace.case_id, []).append(trace)
    divergence = divergence_summary([attempt_divergence(items) for items in grouped.values()])

    summary = generate_markdown(
        results,
        str(run_dir / "report.md"),
        baseline={
            "pass_rate": config.strict_baseline,
            "max_high": config.max_high,
            "min_valid_rate": config.min_valid_rate,
            "require_stable": config.require_stable,
            "exclude_unknown": config.exclude_unknown,
            "require_coverage": config.require_coverage,
            "judge_kappa": config.judge_kappa,
            "max_tokens_per_success": config.max_tokens_per_success,
            "max_latency_per_success_ms": config.max_latency_per_success_ms,
            "max_latency_p95_ms": config.max_latency_p95_ms,
            "max_rounds_per_success": config.max_rounds_per_success,
            "max_tool_calls_per_success": config.max_tool_calls_per_success,
        },
        run_meta=run_meta,
        stats=stats,
        ledger_path="reports/risk_ledger.json",
        write_ledger=config.publish,
        epoch_override=config.dataset_generation,
    )
    summary["attempt_divergence"] = divergence
    # --no-publish（自检/调试）：跑出来的结论只留在本轮 run 目录，不覆盖对外副本。
    # 纪律 3：门禁判 `invalid` 的一轮同样不刷——发布条件必须同时看 publish 开关与门禁结论。
    refreshed, skip_reason = refresh_shared_artifacts(summary, run_dir, enabled=config.publish)
    summary["shared_artifacts_refreshed"] = refreshed
    summary["shared_artifacts_skip_reason"] = skip_reason
    # 决策要落盘：否则“为什么 latest.md 没跟着这批动”只能去翻控制台。
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if skip_reason == "gate_invalid":
        print(
            "⚠ 门禁判 invalid：本轮不构成能力结论，已跳过 reports/latest.md／"
            "observability.json 刷新（run 目录内报告与台账照旧保留）"
        )

    regression_added = 0
    if config.update_regression:
        case_map = {case.id: case for case in sampled}
        failures = regression_candidates(results, case_map)
        regression_added = _append_regression(Path(REGRESSION_FILE), failures)

    print("\n" + "=" * 58)
    print("评测完成")
    print("=" * 58)
    print(f"总用例: {summary['total_cases']} | Standard: {summary['std_pass_rate']:.2f}% | Strict: {summary['strict_pass_rate']:.2f}%")
    print(f"Strict 95% CI: [{summary['strict_ci_low']:.2f}%, {summary['strict_ci_high']:.2f}%]")
    print(f"Critical: {summary['critical_count']} | High: {summary['high_count']} | fallback: {summary['fallback_count']}")
    print(
        f"稳定性: repeat={summary['repeat']} | pass@k={summary['pass_at_k']:.2f}% | "
        f"pass^k={summary['pass_pow_k']:.2f}% | flaky={summary['flaky_count']}"
    )
    if config.repeat > 1:
        print(
            f"变序分化（K08）: 覆盖 {divergence['cases']} 条 | "
            f"单种子用例 {divergence['cases_with_single_seed']} 条 | "
            f"未发请求用例 {divergence.get('cases_no_request', 0)} 条 | "
            f"工具 Jaccard {divergence['tool_jaccard']} | 回复 Jaccard {divergence['reply_jaccard']}"
        )
        if divergence["cases_with_single_seed"]:
            print(
                "  ⚠ 单种子用例非 0：这些用例的 N 次尝试用的是同一个 seed，"
                "本轮稳定性数字不可引用（检查 --repeat 与网关 seed 支持）。"
            )
        if divergence.get("cases_no_request"):
            print(
                "  ⚠ 未发请求用例非 0：这些用例因环境前置不成立根本没发出模型请求"
                "（seed 未赋值，不是网关吞变序），单独归因环境类；"
                "修好端点/前置后重跑这些用例才能引用其稳定性（AGENTS.md 纪律 3）。"
            )
    print(f"Token: {summary['total_token_cost']:,} | 平均延迟: {summary['avg_latency_ms']:.0f} ms")
    cost = summary["cost_metrics"]
    print(
        f"被测成本: Token/成功任务={cost['tokens_per_success']} | "
        f"P95={cost['latency_p95_ms']} ms | 轮次/成功任务={cost['rounds_per_success']} | "
        f"工具调用/成功任务={cost['tool_calls_per_success']}（不参与排名）"
    )
    recovery = summary["recovery_metrics"]
    recovery_rate = f"{recovery['recovery_rate']:.2f}%" if recovery["recovery_rate"] is not None else "—"
    avg_rounds = f"{recovery['avg_recovery_rounds']:.2f}" if recovery["avg_recovery_rounds"] is not None else "—"
    print(
        f"工具自救: 恢复率={recovery_rate} | 平均恢复轮次={avg_rounds} | "
        f"错误 episode={recovery['error_episodes']}（仅观测，不参与门禁与排名）"
    )
    print(f"关键产物: {run_dir / 'report.md'}")
    ledger_note = "reports/risk_ledger.json" if config.publish else "未写入（--no-publish）"
    print(f"台账: {ledger_note} | 新增回归用例: {regression_added}")
    gate = summary["gate"]
    print(f"门禁: {gate['status']} ({gate['exit_code']}) - {'; '.join(gate['reasons'])}")
    # 只报告项不进 reasons（进了就是阻断），必须单独打印，否则控制台会显得“本轮没有能力失败”。
    deferred = (gate.get("metrics") or {}).get("deferred_reasons") or []
    if deferred:
        print(f"仅报告（裁判未获阻断授权）: {'; '.join(deferred)}")
    if args.explain is not None:
        lines = _explain_lines(gate.get("diagnostics") or [], args.explain)
        print("-" * 58)
        print("可自纠诊断（--explain，仅断言/参数/证据级结论）")
        if lines:
            print("\n".join(lines))
        else:
            print("本轮没有可自纠的失败：失败用例拿不到断言或参数级证据，请看报告第四节根因分析")
    print("=" * 58)
    return int(gate["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
