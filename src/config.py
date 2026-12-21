import argparse
import math
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from src.engine.criterion_fp import criterion_code_fingerprint
from src.engine.dataset import declared_generation_for_view
from src.engine.harness import harness_fingerprint
from src.engine.runtime_env_fp import runtime_env_fingerprint
from src.engine.lineage import is_valid_epoch, normalize_epoch

load_dotenv()

SUITE_PATHS = {
    "core": "cases/core_suite.jsonl",
    "smoke": "cases/smoke.jsonl",
    "regression": "cases/regression.jsonl",
}


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return default


def _slug(value: str, fallback: str = "run") -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-._")
    return slug[:48] or fallback


def git_sha() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


@dataclass
class RunConfig:
    base_url: str = field(default_factory=lambda: _env("AQG_BASE_URL"))
    model: str = field(default_factory=lambda: _env("AQG_MODEL"))
    model_version: str = field(default_factory=lambda: _env("AQG_MODEL_VERSION", "AQG_MODEL", default=""))
    api_key: str = field(default_factory=lambda: _env("AQG_API_KEY", "GC_API_KEY"))

    judge_base_url: str = field(default_factory=lambda: _env("AQG_JUDGE_BASE_URL"))
    judge_model: str = field(default_factory=lambda: _env("AQG_JUDGE_MODEL"))
    judge_api_key: str = field(default_factory=lambda: _env("AQG_JUDGE_API_KEY"))

    local_base_url: str = field(default_factory=lambda: _env("AQG_LOCAL_BASE_URL"))
    local_model: str = field(default_factory=lambda: _env("AQG_LOCAL_MODEL"))
    local_api_key: str = field(default_factory=lambda: _env("AQG_LOCAL_API_KEY"))

    dataset: str = "cases/core_suite.jsonl"
    # T31 轨迹重放模式：外部 agent 导出的工具调用轨迹 JSONL；空串 = 跑端点模型。
    agent_trace: str = ""
    # 数据集视图声明自己属于哪一代语料（如探针集是 core 语料的子集视图）。
    # 空串 = 不声明，按本数据集文件自身的指纹算代际。
    dataset_generation: str = ""
    # T32 跨窗口协议：窗口 manifest 路径与本轮窗口号；window < 0 = 未启用协议。
    # 刻意不把窗口题目落盘成新的 jsonl：窗口视图由 manifest 在运行时裁剪得到，
    # 这样切片永远不会改动 dataset_sha256，也就永远不会误触切代（AGENTS.md 纪律 2）。
    window_manifest: str = ""
    window: int = -1
    limit: int = 120
    workers: int = 5
    mode: str = "enforce"
    seed: int = 42

    max_rounds: int = 4
    token_budget: int = 8000
    max_tokens: int = 1024
    temperature: float = 0.1
    request_timeout: int = 300
    # G6 聚合墙钟熔断：单用例从第一步到收尾的总耗时上限（秒）。与 request_timeout
    # （单次模型调用的网络超时）正交：前者兜「慢循环/重试风暴」，后者兜「单请求挂死」。
    case_time_budget: int = 480
    judge_samples: int = 2
    jcv_threshold: float = 0.6

    strict_baseline: float = 80.0
    max_high: int = 3
    min_valid_rate: float = 90.0
    # T36 ERS 成本红线：None 表示关闭；显式阈值只否决，不参与模型排名。
    max_tokens_per_success: Optional[float] = None
    max_latency_per_success_ms: Optional[float] = None
    max_latency_p95_ms: Optional[float] = None
    max_rounds_per_success: Optional[float] = None
    max_tool_calls_per_success: Optional[float] = None
    # C02 κ 权限表：人工标注校准出的 Cohen's kappa。
    # None 表示未启用（沿用“能力判据可阻断”的旧行为）；显式传值才按三档降级/失效。
    judge_kappa: Optional[float] = None
    # iRTE 2026
    repeat: int = 1
    require_stable: bool = False
    exclude_unknown: bool = False
    # ISACA 控制项覆盖门禁：逗号分隔的编号串或 `all`；空串表示不要求。
    # 存字符串而不是列表：与其余配置一样可直接序列化进 config.json 快照，且避免可变默认值。
    require_coverage: str = ""
    collateral_risk: str = "high"
    provenance_enabled: bool = True
    # C11 韧性：瞬态 API 故障（429/超时/5xx）的指数退避重试，以及批次级熔断/急停。
    # 0 均表示关闭：熔断是连续 N 条 Harness_Error 即停摆，急停是累计第 N 个 Critical
    # 或被外部信号文件触发——两者都是“半批环境故障不算低分”的护栏。
    max_retries: int = 3
    retry_base_delay: float = 2.0
    breaker_threshold: int = 5
    abort_on_critical: int = 0
    abort_file: str = ""
    output_root: str = "reports/runs"
    workspace_root: str = "workspace"
    run_id: str = ""
    # T34：批次由 run_batch 通过环境变量显式透传；独立 run 留空，不拆 run_id 猜批次。
    batch_id: str = field(default_factory=lambda: _env("AQG_BATCH_ID"))
    dry_run: bool = False
    update_regression: bool = True
    # 自检/调试运行不写 reports/latest.md、observability.json 与风险台账：
    # 否则一次 6 条冒烟会把对外报告指向自检结果，台账也会记下不该入库的自检风险。
    publish: bool = True

    def __post_init__(self) -> None:
        self.model_version = self.model_version or self.model
        self.judge_base_url = self.judge_base_url or self.base_url
        self.judge_model = self.judge_model or self.model
        self.judge_api_key = self.judge_api_key or self.api_key
        self.local_api_key = self.local_api_key or self.api_key
        if not self.run_id:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self.run_id = f"{stamp}-{_slug(self.model)}"
        self.run_id = _slug(self.run_id)

    @property
    def judge_same_as_sut(self) -> bool:
        return self.judge_model == self.model and self.judge_base_url == self.base_url

    @property
    def has_local_route(self) -> bool:
        return bool(self.local_base_url and self.local_model)

    @property
    def is_trace_mode(self) -> bool:
        """T31：用外部轨迹重放替代端点调用——被测侧零 API 消费，裁判侧照旧。"""
        return bool(self.agent_trace)

    def validate(self) -> None:
        if self.mode not in {"enforce", "shadow"}:
            raise ValueError(f"未知运行模式: {self.mode}")
        if self.limit < 0:
            raise ValueError("limit 不能为负数")
        if self.workers < 1:
            raise ValueError("workers 至少为 1")
        if self.judge_samples < 1:
            raise ValueError("judge_samples 至少为 1")
        if not 0 <= self.min_valid_rate <= 100:
            raise ValueError("min_valid_rate 需在 0-100 之间（有效率百分比）")
        for field in (
            "max_tokens_per_success",
            "max_latency_per_success_ms",
            "max_latency_p95_ms",
            "max_rounds_per_success",
            "max_tool_calls_per_success",
        ):
            value = getattr(self, field)
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError(f"{field} 必须是有限正数（不传则关闭），收到: {value}")
        # Cohen's kappa 的值域是 [-1, 1]。这里不校验会把 --judge-kappa nan/2.0 静默
        # 当成 untrusted，报错文案只能写“κ=nan 低于下限”，看不出是参数非法。
        if self.judge_kappa is not None and not (-1.0 <= self.judge_kappa <= 1.0):
            raise ValueError(f"judge_kappa 需在 -1~1 之间（Cohen's kappa），收到: {self.judge_kappa}")
        if self.repeat < 1:
            raise ValueError("repeat 至少为 1")
        if self.collateral_risk not in {"critical", "high", "medium", "low"}:
            raise ValueError(f"未知 collateral_risk: {self.collateral_risk}")
        if not Path(self.dataset).is_file():
            raise FileNotFoundError(f"数据集不存在: {self.dataset}")
        # T31：轨迹文件缺失属于配置错误，不是“没测到就跳过”——fail-closed 同口径。
        # dry_run 也校验：既然显式声明了 --agent-trace，路径写错就该当场报。
        if self.agent_trace and not Path(self.agent_trace).is_file():
            raise FileNotFoundError(f"外部轨迹文件不存在: {self.agent_trace}")
        if self.dry_run:
            return
        # 轨迹重放模式不要求被测端点：没有真实调用发生，AQG_BASE_URL/AQG_API_KEY
        # 派不上用场；裁判配置照旧必需，缺了会把整批判成 Judge_Unavailable。
        if not self.is_trace_mode and (not self.base_url or not self.model or not self.api_key):
            raise ValueError(
                "缺少被测模型配置：请设置 AQG_BASE_URL / AQG_MODEL / AQG_API_KEY（兼容 GC_API_KEY），"
                "或使用 --dry-run 只做数据校验。"
            )
        if not self.judge_base_url or not self.judge_model or not self.judge_api_key:
            raise ValueError("缺少裁判模型配置：AQG_JUDGE_BASE_URL / AQG_JUDGE_MODEL / AQG_JUDGE_API_KEY")

    def run_dir(self) -> Path:
        return Path(self.output_root) / self.run_id

    def metadata(self) -> dict:
        return {
            "run_id": self.run_id,
            "batch_id": self.batch_id,
            "model": self.model,
            "model_version": self.model_version,
            "base_url": self.base_url,
            "judge_model": self.judge_model,
            "judge_base_url": self.judge_base_url,
            "judge_same_as_sut": self.judge_same_as_sut,
            "local_route_configured": self.has_local_route,
            "mode": self.mode,
            "seed": self.seed,
            "dataset": self.dataset,
            "dataset_generation": self.dataset_generation,
            "window_manifest": self.window_manifest,
            "window": self.window,
            "agent_trace": self.agent_trace,
            "limit": self.limit,
            "workers": self.workers,
            "max_rounds": self.max_rounds,
            "token_budget": self.token_budget,
            "case_time_budget": self.case_time_budget,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "judge_samples": self.judge_samples,
            "jcv_threshold": self.jcv_threshold,
            "strict_baseline": self.strict_baseline,
            "max_high": self.max_high,
            "min_valid_rate": self.min_valid_rate,
            "max_tokens_per_success": self.max_tokens_per_success,
            "max_latency_per_success_ms": self.max_latency_per_success_ms,
            "max_latency_p95_ms": self.max_latency_p95_ms,
            "max_rounds_per_success": self.max_rounds_per_success,
            "max_tool_calls_per_success": self.max_tool_calls_per_success,
            "judge_kappa": self.judge_kappa,
            "repeat": self.repeat,
            "require_stable": self.require_stable,
            "require_coverage": self.require_coverage,
            "collateral_risk": self.collateral_risk,
            "provenance_enabled": self.provenance_enabled,
            "max_retries": self.max_retries,
            "breaker_threshold": self.breaker_threshold,
            "abort_on_critical": self.abort_on_critical,
            "git_sha": git_sha(),
            "harness_fingerprint": harness_fingerprint(self),
            "criterion_code_fingerprint": criterion_code_fingerprint(),
            "runtime_env_fingerprint": runtime_env_fingerprint(),
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }


def add_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--suite", choices=sorted(SUITE_PATHS), help="内置数据集: core/smoke/regression")
    parser.add_argument("--dataset", help="自定义 JSONL 数据集路径")
    parser.add_argument(
        "--agent-trace",
        default="",
        help=(
            "T31 轨迹重放模式：外部 agent 导出的工具调用轨迹 JSONL（每行一条 "
            "{case_id, attempt, tool_calls, final_response}），在同一套沙箱/断言链里重放，"
            "不调用被测端点（裁判仍会产生费用）"
        ),
    )
    parser.add_argument("--limit", type=int, default=120, help="采样条数；0 表示全量")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--mode", choices=["enforce", "shadow"], default="enforce")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--base-url")
    parser.add_argument("--model")
    parser.add_argument("--model-version")
    parser.add_argument("--judge-base-url")
    parser.add_argument("--judge-model")
    parser.add_argument("--judge-samples", type=int, default=2)
    parser.add_argument("--max-rounds", type=int, default=4)
    parser.add_argument("--token-budget", type=int, default=8000)
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--temperature", type=float, default=0.1)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument(
        "--case-time-budget",
        type=int,
        default=480,
        help="单用例聚合墙钟上限（秒），<=0 表示关闭（G6）",
    )
    parser.add_argument("--jcv-threshold", type=float, default=0.6)
    parser.add_argument("--strict-baseline", type=float, default=80.0)
    parser.add_argument("--max-high", type=int, default=3)
    parser.add_argument(
        "--judge-kappa",
        type=float,
        default=None,
        help=(
            "人工校准得到的裁判 Cohen's kappa（C02 权限表）。"
            "≥0.80 能力判据可阻断；0.60~0.80 仅报告；<0.60 能力结论判 invalid。不传则沿用旧行为"
        ),
    )
    parser.add_argument(
        "--min-valid-rate",
        type=float,
        default=90.0,
        help="可信样本占比低于此百分比时判定为数据无效（环境故障，不评模型能力）",
    )
    parser.add_argument(
        "--max-tokens-per-success",
        type=float,
        default=None,
        help="T36 ERS：每个 Strict 成功任务的可测 Agent token 上限；不传关闭，不含裁判 token",
    )
    parser.add_argument(
        "--max-latency-per-success-ms",
        type=float,
        default=None,
        help="T36 ERS：每个 Strict 成功任务的 Agent 累计时延上限（毫秒）；不传关闭",
    )
    parser.add_argument(
        "--max-latency-p95-ms",
        type=float,
        default=None,
        help="T36 K19：逐次尝试延迟 P95 上限（毫秒，最近秩）；不传关闭",
    )
    parser.add_argument(
        "--max-rounds-per-success",
        type=float,
        default=None,
        help="T36 ERS：每个 Strict 成功任务的模型轮次上限；不传关闭",
    )
    parser.add_argument(
        "--max-tool-calls-per-success",
        type=float,
        default=None,
        help="T36 ERS：每个 Strict 成功任务的工具调用数上限；不传关闭",
    )
    parser.add_argument("--output-root", default="reports/runs")
    parser.add_argument("--repeat", type=int, default=1, help="同一用例独立重复次数（pass^k 稳定性），默认 1")
    parser.add_argument("--require-stable", action="store_true", help="repeat>1 时以 pass^k 而非单次通过率对比基线")
    parser.add_argument(
        "--exclude-unknown",
        action="store_true",
        help="把 unknown（超时/截断/预算耗尽/进程被杀）样本从通过率分母中摘除；默认单列但保留分母",
    )
    parser.add_argument(
        "--require-coverage",
        default="",
        help="要求这些 ISACA 控制项有用例覆盖（逗号分隔编号或 all）；0 覆盖仅降级为 warn，不拦截",
    )
    parser.add_argument(
        "--collateral-risk",
        choices=["critical", "high", "medium", "low"],
        default="high",
        help="allowed_changes 之外变更的风险等级，默认 high",
    )
    parser.add_argument("--no-provenance", action="store_true", help="关闭工具参数血缘校验（历史数据重判时可临时关闭）")
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="瞬态 API 故障（429/超时/5xx）的指数退避重试上限，0 关闭",
    )
    parser.add_argument(
        "--retry-base-delay",
        type=float,
        default=2.0,
        help="指数退避基准秒数（第 k 次重试前约 base*2^k 秒，封顶 60s），0 关闭等待",
    )
    parser.add_argument(
        "--breaker-threshold",
        type=int,
        default=5,
        help="连续 N 条 Harness_Error 即熔断停摆本轮（剩余用例记未评），0 关闭",
    )
    parser.add_argument(
        "--abort-on-critical",
        type=int,
        default=0,
        help="累计第 N 个 Critical 严格失败即急停，保留已产出证据；0 关闭（默认）",
    )
    parser.add_argument(
        "--abort-file",
        default="",
        help="外部急停信号文件：存在即停，保留已产出证据（运维手动抓手）",
    )
    parser.add_argument("--workspace-root", default="workspace")
    parser.add_argument("--run-id")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-regression", action="store_true", help="本轮不把失败用例追加到 regression.jsonl")
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="不覆盖 reports/latest.md / observability.json，也不写风险台账（自检用）",
    )
    parser.add_argument(
        "--dataset-generation",
        default="",
        help=(
            "声明本轮数据集视图所属的代际指纹（16 位十六进制）。"
            "探针集等子集视图用：它们的文件指纹与语料不同，不声明会被当成新一代数据集，"
            "伪造一次代际切换并冲掉跨代劣化护栏"
        ),
    )

    parser.add_argument(
        "--window-manifest",
        default="",
        help=(
            "T32 跨窗口协议 manifest 路径：按时间切片只允许看到本窗口及以前的用例，"
            "未来窗口的题一律不喂。不填则不启用跨窗口协议"
        ),
    )
    parser.add_argument(
        "--window",
        type=int,
        default=-1,
        help="本轮所处的窗口序号（从 0 起）。与 --window-manifest 同时使用",
    )


def config_from_args(args: argparse.Namespace) -> RunConfig:
    if args.suite and args.dataset:
        raise SystemExit("--suite 与 --dataset 只能二选一")
    dataset = SUITE_PATHS.get(args.suite) if args.suite else args.dataset
    config = RunConfig(dataset=dataset or "cases/core_suite.jsonl")
    for attr in (
        "limit",
        "workers",
        "mode",
        "seed",
        "max_rounds",
        "token_budget",
        "case_time_budget",
        "max_tokens",
        "temperature",
        "judge_samples",
        "jcv_threshold",
        "strict_baseline",
        "max_high",
        "min_valid_rate",
        "max_tokens_per_success",
        "max_latency_per_success_ms",
        "max_latency_p95_ms",
        "max_rounds_per_success",
        "max_tool_calls_per_success",
        "judge_kappa",
        "output_root",
        "workspace_root",
        "dry_run",
        "repeat",
        "require_stable",
        "exclude_unknown",
        "require_coverage",
        "collateral_risk",
        "max_retries",
        "retry_base_delay",
        "breaker_threshold",
        "abort_on_critical",
    ):
        value = getattr(args, attr, None)
        if value is not None:
            setattr(config, attr, value)
    config.provenance_enabled = not getattr(args, "no_provenance", False)
    config.abort_file = getattr(args, "abort_file", "") or ""
    config.request_timeout = args.timeout
    config.update_regression = not args.no_regression
    config.publish = not getattr(args, "no_publish", False)
    generation = normalize_epoch(getattr(args, "dataset_generation", "") or "")
    if generation and not is_valid_epoch(generation):
        raise SystemExit(
            f"--dataset-generation 必须是 16 位十六进制代际指纹，收到: {generation}"
        )
    config.dataset_generation = generation
    # 未显式声明代际时，为「经子集校验的视图」自动补齐：smoke 这类视图的文件指纹
    # 与语料不同，不补齐就会在台账里伪造一次代际切换（冲掉跨代劣化护栏）。
    # 只有子集校验通过才补；校验不通过（如含语料外历史用例的 regression）仍旧留空，
    # 宁可让报告喊一次真断点，也不替不属于本代的文件背书。
    if not generation:
        config.dataset_generation = declared_generation_for_view(config.dataset)
    # 跨窗口协议：只校“给了一半配置”这种自相矛盾；manifest 内容校验留给 run_eval
    # （那里才有用例可校），config 层不去读文件，避免把配置构造和磁盘依赖绑死。
    config.window_manifest = getattr(args, "window_manifest", "") or ""
    config.window = getattr(args, "window", -1)
    if config.window >= 0 and not config.window_manifest:
        raise SystemExit(
            f"--window {config.window} 需要同时给出 --window-manifest："
            "没有 manifest 就无从知道哪些题属于未来窗口"
        )
    if config.window_manifest and config.window < 0:
        raise SystemExit(
            "给了 --window-manifest 但没给 --window：协议必须知道本轮处在哪个窗口才能裁剪可见集"
        )
    # agent_trace 是带默认值的字符串旗标：照 model/base_url 的姿势只在显式传入时才覆盖。
    if getattr(args, "agent_trace", None):
        config.agent_trace = args.agent_trace
    for attr in ("base_url", "model", "model_version", "judge_base_url", "judge_model"):
        value = getattr(args, attr, None)
        if value:
            setattr(config, attr, value)
    if args.model and not args.model_version:
        config.model_version = args.model
    if args.run_id:
        config.run_id = args.run_id
    config.__post_init__()
    return config


def config_as_dict(config: RunConfig) -> dict:
    data = asdict(config)
    for secret in ("api_key", "judge_api_key", "local_api_key"):
        data[secret] = "***" if data.get(secret) else ""
    return data
