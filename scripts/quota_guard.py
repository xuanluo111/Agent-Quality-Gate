#!/usr/bin/env python3
"""额度守卫：把「跑完还要多少 token」算到**账户**级，不够就落急停信号。

为什么需要它：一次 271 题 × 2 模型的批次里，裁判侧要占掉全部消耗的六成以上，而
裁判账户往往没有可查的余额接口。真正的约束从来不是总量，是最紧的那个账户。

设计边界（刻意不做的事，别在改代码时顺手加回来）：
- **不联网**：现金余额（如 DeepSeek `/user/balance` 的 ¥）换不成 token——本仓没有
  可核验的厂商价目表，拿不准换算率的数字不能进判定，只能进人的眼睛。
- **不猜容量**：容量只吃 `--capacity` 显式读数；没给的账户一律 UNKNOWN（不外推、
  不写急停），因为「凭未知就停批」会把能跑完的批次误杀，「凭未知就说够」是造假。
- **只看得见这份日志的消耗**：同一账户被别的进程/批次共用时，守卫看到的只是局部。

与引擎的接缝：写出的信号文件正是 `run_eval --abort-file` 的契约（存在即停、保留已
产出证据），`run_batch --abort-file` 会把它透传给每个子进程并在**开下一个模型前**再查
一次。信号路径按仓库根解析（子进程 cwd=仓库根），建议一律写绝对路径。

怎么用（两种模式）：
  # 起跑前规划：拿上一批同规模日志的单条均值，按 271 题整批预估
  python scripts/quota_guard.py --log logs/live-20261210-2012.log --cases 271 \
      --capacity sensenova=5000000 --capacity deepseek=1200000
  # 跑中看守：每 60s 重读日志，最紧的账户不够就落急停信号
  python scripts/quota_guard.py --log logs/batch-xxx.log --checks 0 --interval 60 \
      --capacity sensenova=5000000 --abort-file reports/abort-quota.signal
退出码：0=够｜1=判定不足（已落或应落急停）｜2=有账户容量未知（**不是**「够」）｜3=输入有问题。
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 进度行形如：[12/247] LOW L=llm strict=PASS attempts=2 target_tokens=4070 judge_tokens=7605
PROGRESS_RE = re.compile(
    r"^\[(?P<done>\d+)/(?P<total>\d+)\]\s+\S+\s+L=(?P<layer>\w+)\s+strict=\w+\s+"
    r"attempts=\d+\s+target_tokens=(?P<target>\d+)\s+judge_tokens=(?P<judge>\d+)"
)
# 每个模型开跑时的一行自述，用来把进度行归到正确的被测模型上
RUN_START_RE = re.compile(
    r"^开始评测 \| run_id=\S+\s+\| mode=\S+\s+\| model=(?P<model>\S+)\s+\| judge=(?P<judge>\S+)"
)

RC_OK = 0
RC_ABORTED = 1
RC_UNKNOWN = 2
RC_BAD_INPUT = 3


@dataclass
class Usage:
    """某个被测模型在本份日志里的实测消耗（条数按用例计，不按 attempt 计）。"""

    model: str
    judge: str = ""
    total: int = 0          # 日志声明的用例总数
    done: int = 0           # 已完成的用例数
    target: int = 0         # 被测侧累计 token
    judge_tokens: int = 0   # 裁判侧累计 token（rule 层短路的样本恒为 0）
    llm_cases: int = 0      # 真正走了 LLM 裁判的用例数

    @property
    def per_case_target(self) -> float:
        return self.target / self.done if self.done else 0.0

    @property
    def per_case_judge(self) -> float:
        return self.judge_tokens / self.done if self.done else 0.0


def parse_log(text: str) -> list[Usage]:
    """按「当前被测模型」分桶累计进度行。

    `target_tokens` 与 `judge_tokens` 都已是**每案全量**：前者由 run_eval 取该 case
    全部 trace 之和，后者先被 `judge.py` 按 judge_samples 求和、再被
    `stability.merge_attempts` 按 repeat 求和。所以这里只逐行相加，任何再乘 repeat
    或 judge_samples 的做法都会把成本翻倍虚高。

    `done` 跟的是进度行里的**用例序号**（取最大值）而不是行数：重判/重试的日志会让
    同一用例出现多行，那样 token 被重复累加、用例数不变 → 单条均值偏高 → 判定只会
    更保守，不会把该停的批次放行。
    """
    usages: dict[str, Usage] = {}
    current_model, current_judge = "", ""
    for line in text.splitlines():
        started = RUN_START_RE.match(line.strip())
        if started:
            current_model = started.group("model")
            current_judge = started.group("judge")
            usages.setdefault(current_model, Usage(model=current_model, judge=current_judge))
            if current_judge:
                usages[current_model].judge = current_judge
            continue
        prog = PROGRESS_RE.match(line.strip())
        if not prog:
            continue
        model = current_model or "(unknown)"
        usage = usages.setdefault(model, Usage(model=model, judge=current_judge))
        usage.total = max(usage.total, int(prog.group("total")))
        usage.done = max(usage.done, int(prog.group("done")))
        usage.target += int(prog.group("target"))
        usage.judge_tokens += int(prog.group("judge"))
        if prog.group("layer") == "llm":
            usage.llm_cases += 1
    return list(usages.values())


@dataclass
class Account:
    """一个计费账户：容量（人工读数）＋ 归属到它的名下累计需求。"""

    name: str
    capacity: int | None = None      # None = 未知，一律 UNKNOWN
    used_at_reading: int = 0         # 读数那一刻该账户已消耗，用于把后续增长扣掉
    need: int = 0                    # 跑完还需要的 token（已含余量）
    used: int = 0                    # 本批已消耗
    sources: list[str] = field(default_factory=list)


def ceil_tokens(value: float) -> int:
    """向上取整成整数 token，但先抹掉浮点噪声。

    `900 × 1.1` 在二进制浮点里是 `990.0000000000001`，直接取整会变成 991——这种 +1
    不是保守，是让数字没法手算复核。抹掉的是小数 6 位以内的误差，方向仍然是只更保守。
    """
    return int(-(-round(value, 6) // 1))


def project_accounts(
    usages: list[Usage],
    *,
    cases: int | None,
    model_accounts: dict[str, str],
    judge_account: str,
    capacities: dict[str, int],
    margin: float,
    readings: dict[str, int] | None = None,
) -> dict[str, Account]:
    """把每个模型的实测均值折算成账户级需求。

    `cases` 为 None 时是**跑中看守**：需求 = 未完成的用例数 × 该模型单条均值；
    给了 `cases` 时是**起跑前规划**：整批都还没跑，需求 = cases × 均值。

    `readings` 是跨轮询保存的「读数时点已消耗」快照：容量是人在某一刻从控制台抄下来
    的数，读数之前那批消耗已经体现在这个数里了，再扣一遍就是双倍计费；只有读数**之后**
    的增长才要从容量里减掉。首轮把当时的已消耗记为基准，后续轮次沿用该基准。
    """
    accounts: dict[str, Account] = {}
    snapshot = readings if readings is not None else {}

    def ensure(name: str) -> Account:
        if name not in accounts:
            accounts[name] = Account(name=name, capacity=capacities.get(name))
        return accounts[name]

    for usage in usages:
        if usage.done == 0:
            continue                      # 没有任何实测，不外推
        target_acc = ensure(model_accounts.get(usage.model, usage.model))
        judge_acc = ensure(judge_account or usage.judge or "(judge)")
        if cases is None:
            target_acc.used += usage.target
            judge_acc.used += usage.judge_tokens
        target_acc.sources.append(f"{usage.model}.target")
        judge_acc.sources.append(f"{usage.model}.judge(L={usage.llm_cases}/{usage.done})")
        remaining = usage.total - usage.done if cases is None else cases
        if remaining <= 0:
            continue                      # 已经跑完：只记消耗，不再计需求
        target_need = remaining * usage.per_case_target
        judge_need = remaining * usage.per_case_judge
        target_acc.need += ceil_tokens(target_need * margin)     # 方向只更保守
        judge_acc.need += ceil_tokens(judge_need * margin)
    for acc in accounts.values():
        acc.used_at_reading = snapshot.setdefault(acc.name, acc.used)
        if acc.capacity is not None and cases is None:
            acc.capacity = max(0, acc.capacity - max(0, acc.used - acc.used_at_reading))
    return accounts


def verdict(acc: Account) -> str:
    """OK / TIGHT / INSUFFICIENT / UNKNOWN——UNKNOWN 永不折算成 OK。"""
    if acc.need <= 0:
        return "OK"          # 没有需求就无所谓够不够（含整批已跑完），不必拿未知容量吓人
    if acc.capacity is None:
        return "UNKNOWN"
    if acc.need > acc.capacity:
        return "INSUFFICIENT"
    if acc.capacity and acc.need >= acc.capacity * 0.9:
        return "TIGHT"
    return "OK"


def render(accounts: dict[str, Account], *, mode: str) -> list[str]:
    lines = [f"[{mode}] 账户级核算"]
    for acc in sorted(accounts.values(), key=lambda a: a.name):
        cap = "未知" if acc.capacity is None else f"{acc.capacity:,}"
        lines.append(
            f"  {acc.name}: 还需≈{acc.need:,} | 可用≈{cap} | {verdict(acc)}"
            + (f" | 本批已用 {acc.used:,}" if acc.used else "")
            + (f" | 来源 {', '.join(sorted(set(acc.sources)))}" if acc.sources else "")
        )
    return lines


def write_abort(path: Path, reason: str) -> str:
    """落急停信号。已存在就**不覆写**：别人的停批原因不能被本轮盖掉。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return "already-present"
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    path.write_text(f"# AQG 额度守卫急停\n# {stamp}\n{reason}\n", encoding="utf-8")
    return "written"


def parse_kv(items: list[str], *, kind: str) -> dict[str, int | str]:
    """解析 `NAME=VALUE` 形参数；值要求整数时非整数即失败关闭，不静默丢弃。"""
    out: dict[str, int | str] = {}
    for item in items:
        name, sep, value = item.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name or not value:
            raise ValueError(f"--{kind} 需要 NAME=VALUE 形式，收到 {item!r}")
        if kind == "capacity":
            if not re.fullmatch(r"\d+", value):
                raise ValueError(f"--capacity 的值必须是整数 token，收到 {item!r}")
            out[name] = int(value)
        else:
            out[name] = value
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="额度守卫：按一手日志把跑完还需要的 token 算到账户级，不够就写急停信号",
    )
    parser.add_argument("--log", required=True, help="批量评测日志（run_batch 的 stdout 落盘件）")
    parser.add_argument("--capacity", action="append", default=[], metavar="ACCOUNT=TOKENS",
                        help="控制台读到的剩余 token，可重复；未给的账户判 UNKNOWN")
    parser.add_argument("--model-account", action="append", default=[], metavar="MODEL=ACCOUNT",
                        help="被测模型归属的计费账户；未给的默认与模型同名")
    parser.add_argument("--judge-account", default="", metavar="ACCOUNT",
                        help="裁判 token 归属的计费账户；未给的默认取日志自述的裁判模型名")
    parser.add_argument("--cases", type=int, default=None, metavar="N",
                        help="起跑前规划模式：按 N 题整批预估（不给则是跑中看守）")
    parser.add_argument("--margin", type=float, default=1.1,
                        help="需求放大系数，默认 1.1（只更保守，不得调低到 <1 让门禁变松）")
    parser.add_argument("--abort-file", action="append", default=[], metavar="PATH",
                        help="判定不足时写入的急停信号，可重复（对应 run_eval/run_batch --abort-file）")
    parser.add_argument("--interval", type=int, default=60, help="看守模式轮询秒数，默认 60")
    parser.add_argument("--checks", type=int, default=1, help="轮询次数，0 表示一直守（默认 1 次）")
    return parser


@dataclass
class GuardState:
    """跨轮询的记忆：容量读数基准（按账户）＋ 日志是否还在推进。

    日志停着不动时，守卫每轮算出的数字都一样、看起来「一切正常」——那正是最容易
    骗人的时刻（评测可能已经崩了或被别的抓手停掉），所以要把「没有增长」显式说出来。
    """

    readings: dict[str, int] = field(default_factory=dict)
    last_done: int = -1
    stale_rounds: int = 0


def one_pass(args, state: GuardState | None = None) -> int:
    if state is None:
        state = GuardState()
    log_path = Path(args.log)
    if not log_path.is_file():
        print(f"额度守卫：日志不存在 {log_path}", file=sys.stderr)
        return RC_BAD_INPUT
    if args.margin < 1:
        print(f"额度守卫：--margin 不得小于 1（当前 {args.margin}），那是在放宽判定", file=sys.stderr)
        return RC_BAD_INPUT
    try:
        capacities = {k: int(v) for k, v in parse_kv(args.capacity, kind="capacity").items()}
        model_accounts = {str(k): str(v) for k, v in parse_kv(args.model_account, kind="model-account").items()}
    except ValueError as exc:
        print(f"额度守卫：{exc}", file=sys.stderr)
        return RC_BAD_INPUT

    usages = parse_log(log_path.read_text(encoding="utf-8", errors="replace"))
    if not any(u.done for u in usages):
        print("额度守卫：日志里没有任何进度行，无法核算（拒绝凭空外推）", file=sys.stderr)
        return RC_BAD_INPUT

    total_done = sum(u.done for u in usages)
    if total_done == state.last_done:
        state.stale_rounds += 1
    else:
        state.stale_rounds = 0
        state.last_done = total_done

    accounts = project_accounts(
        usages,
        cases=args.cases,
        model_accounts=model_accounts,
        judge_account=args.judge_account,
        capacities=capacities,
        margin=args.margin,
        readings=state.readings,
    )
    for line in render(accounts, mode="plan" if args.cases else "watch"):
        print(line)
    if state.stale_rounds:
        print(
            f"  ⚠ 日志较上一轮没有推进（累计 {total_done} 条已完成，连续 {state.stale_rounds} 轮无增长）："
            "评测可能已停或写盘滞后，本数字不代表实时状态",
            file=sys.stderr,
        )
    if not any(acc.need for acc in accounts.values()):
        print("  说明：按日志口径已无待跑用例，本轮没有额度需求可核算")

    insufficient = [a for a in accounts.values() if verdict(a) == "INSUFFICIENT"]
    unknown = [a for a in accounts.values() if verdict(a) == "UNKNOWN" and a.need > 0]
    if insufficient and args.abort_file:
        reason = "额度不足：" + "；".join(
            f"{a.name} 还需≈{a.need:,} > 可用≈{a.capacity:,}" for a in insufficient
        ) + f"（日志 {args.log}，余量系数 {args.margin}）"
        for raw in args.abort_file:
            # 打印绝对路径：run_eval 子进程的 cwd 是仓库根，相对路径两边必须指到同一个文件
            print(f"  急停信号 {Path(raw).resolve()}: {write_abort(Path(raw), reason)}")
    elif insufficient:
        print("  提示：判定不足但未给 --abort-file，只报不停")

    if insufficient:
        return RC_ABORTED
    if unknown:
        print("  ⚠ 有账户容量未知，本结果**不构成**「够跑完」的结论", file=sys.stderr)
        return RC_UNKNOWN
    return RC_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.checks < 0:
        print("额度守卫：--checks 不能为负", file=sys.stderr)
        return RC_BAD_INPUT
    if args.interval < 0:
        print("额度守卫：--interval 不能为负", file=sys.stderr)
        return RC_BAD_INPUT
    state = GuardState()
    rounds = args.checks if args.checks > 0 else None      # 0 = 一直守到判定出现为止
    index = 0
    rc = RC_OK
    while rounds is None or index < rounds:
        index += 1
        rc = one_pass(args, state)
        if rc in (RC_BAD_INPUT, RC_ABORTED):
            break                                          # 输入有问题或已落急停：不必再守
        if rounds is not None and index >= rounds:
            break
        time.sleep(args.interval)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
