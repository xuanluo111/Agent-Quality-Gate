"""额度守卫的单测：钉住「算到账户级」这条链路上最容易出错的四个面——
归户、倍率、失败关闭方向、以及急停信号不许覆盖别人的停批原因。
"""
from pathlib import Path

import quota_guard as qg

# 一份 10 题、跑到第 3 题的两模型日志片段（数字刻意取整，方便手算复核）
LOG_HEAD = (
    "批量评测启动 | 批次=t | 模型数=2 | 串行执行 | dry_run=False\n"
    "[1/2] 开始评测 m1 | model=m1 | base_url=https://x\n"
    "开始评测 | run_id=r1 | mode=enforce | model=m1 | judge=j1 | sample=10/10\n"
)
PROGRESS_3 = (
    "[1/10] LOW L=llm strict=PASS attempts=2 target_tokens=1000 judge_tokens=2000 elapsed=0.1m eta=1m\n"
    "[2/10] LOW L=rule strict=FAIL attempts=1 target_tokens=300 judge_tokens=0 elapsed=0.2m eta=1m\n"
    "[3/10] CRITICAL L=llm strict=PASS attempts=3 target_tokens=500 judge_tokens=1500 elapsed=0.3m eta=1m\n"
)
MODEL_2 = (
    "[2/2] 开始评测 m2 | model=m2 | base_url=https://y\n"
    "开始评测 | run_id=r2 | mode=enforce | model=m2 | judge=j1 | sample=10/10\n"
)


def write_log(tmp_path, text, name="batch.log"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def run(tmp_path, text, *extra, name="batch.log"):
    log = write_log(tmp_path, text, name)
    return qg.main(["--log", str(log), *extra])


def test_parse_log_attributes_progress_to_running_model(tmp_path):
    """进度行本身不带模型名，全靠「开始评测」自述归户——归错账户等于把成本算给别人。"""
    text = LOG_HEAD + PROGRESS_3 + MODEL_2 + "[1/10] LOW L=llm strict=PASS attempts=1 target_tokens=100 judge_tokens=200 elapsed=0.1m eta=1m\n"
    usages = {u.model: u for u in qg.parse_log(text)}
    assert set(usages) == {"m1", "m2"}
    assert usages["m1"].judge == "j1"
    assert (usages["m1"].done, usages["m1"].total) == (3, 10)
    assert usages["m1"].target == 1800
    assert usages["m1"].judge_tokens == 3500
    assert (usages["m2"].done, usages["m2"].target) == (1, 100)


def test_parse_log_does_not_re_multiply_repeat_or_judge_samples():
    """`target_tokens`/`judge_tokens` 已是每案全量（judge 按 samples 求和、merge 按 repeat 求和）。
    这里再乘一次就是把成本虚高一倍，进而把能跑完的批次误判成额度不足。
    """
    text = LOG_HEAD + "[3/10] LOW L=llm strict=PASS attempts=3 target_tokens=600 judge_tokens=900 elapsed=0.1m eta=1m\n"
    usage = qg.parse_log(text)[0]
    # done 取进度行的用例序号（不是行数）；token 逐行相加，绝不因 attempts=3 再乘一次
    assert (usage.done, usage.target, usage.judge_tokens) == (3, 600, 900)


def test_parse_log_done_follows_case_index_not_line_count():
    """重判/重试的日志里同一用例可能有多行：done 必须跟用例序号走，否则剩余数会被算少。"""
    text = LOG_HEAD + (
        "[1/10] LOW L=llm strict=PASS attempts=1 target_tokens=100 judge_tokens=100 elapsed=0.1m eta=1m\n"
        "[2/10] LOW L=llm strict=PASS attempts=1 target_tokens=100 judge_tokens=100 elapsed=0.1m eta=1m\n"
        "[2/10] LOW L=llm strict=FAIL attempts=1 target_tokens=100 judge_tokens=100 elapsed=0.2m eta=1m\n"
    )
    usage = qg.parse_log(text)[0]
    assert usage.done == 2 and usage.target == 300              # 重复行让均值偏高＝更保守


def test_parse_log_counts_rule_layer_case_with_zero_judge_tokens():
    """rule 层短路不产生裁判 token，但它仍是一条已完成的用例：漏计会让单条均值虚高。"""
    text = LOG_HEAD + "[1/10] LOW L=rule strict=PASS attempts=1 target_tokens=300 judge_tokens=0 elapsed=0.1m eta=1m\n"
    usage = qg.parse_log(text)[0]
    assert usage.done == 1 and usage.llm_cases == 0
    assert usage.per_case_judge == 0.0


def test_watch_mode_need_is_remaining_cases_times_mean_with_margin():
    """看守模式只该为「还没跑的那些题」要额度，且方向必须更保守（向上取整）。"""
    text = LOG_HEAD + PROGRESS_3
    accounts = qg.project_accounts(
        qg.parse_log(text),
        cases=None,
        model_accounts={},
        judge_account="judgeacc",
        capacities={},
        margin=1.1,
    )
    # 被测：均值 1800/3=600，余 7 条 → 600×7×1.1 = 4620
    assert accounts["m1"].need == 4620
    # 裁判：均值 3500/3，余 7 条 → ×1.1 = 8983.33…，向上取整 8984
    assert accounts["judgeacc"].need == 8984
    assert accounts["m1"].used == 1800


def test_plan_mode_projects_the_whole_batch():
    """起跑前规划：整批都还没跑，需求按满额 cases 算，不能因为日志已完成而算出 0。"""
    text = LOG_HEAD + PROGRESS_3
    accounts = qg.project_accounts(
        qg.parse_log(text),
        cases=271,
        model_accounts={"m1": "acct1"},
        judge_account="judgeacc",
        capacities={},
        margin=1.1,
    )
    # 被测：600 × 271 × 1.1 = 178860；裁判：3500/3 × 271 × 1.1 = 347783.33… → 347784
    assert accounts["acct1"].need == 178860
    assert accounts["judgeacc"].need == 347784
    # 规划模式下没有「已消耗」可谈：本批还没花钱
    assert accounts["acct1"].used == 0


def test_capacity_reading_is_not_double_counted_but_decays_with_growth():
    """容量是人某一刻抄下的读数：读数前的消耗已含在里面，再扣一遍就是双倍计费；
    但读数之后本批又吃掉的部分必须扣掉，否则看守越跑越乐观。
    """
    accounts_first = qg.project_accounts(
        qg.parse_log(LOG_HEAD + PROGRESS_3),
        cases=None,
        model_accounts={},
        judge_account="j",
        capacities={"m1": 100000},
        margin=1.1,
        readings={},
    )
    assert accounts_first["m1"].capacity == 100000          # 首轮不重复扣

    readings = {"m1": 1800, "j": 3500}                       # 读数那一刻的已消耗
    grew = LOG_HEAD + PROGRESS_3 + (
        "[4/10] LOW L=llm strict=PASS attempts=1 target_tokens=1000 judge_tokens=1000 elapsed=0.4m eta=1m\n"
    )
    accounts_second = qg.project_accounts(
        qg.parse_log(grew),
        cases=None,
        model_accounts={},
        judge_account="j",
        capacities={"m1": 100000},
        margin=1.1,
        readings=readings,
    )
    assert accounts_second["m1"].used == 2800
    assert accounts_second["m1"].capacity == 100000 - 1000  # 只扣读数之后的增长


def test_models_can_share_one_account(tmp_path):
    """两个被测模型同属一个计费账户时，需求必须合并核算，不能各看各的。"""
    text = LOG_HEAD + PROGRESS_3 + MODEL_2 + "[1/10] LOW L=llm strict=PASS attempts=1 target_tokens=100 judge_tokens=200 elapsed=0.1m eta=1m\n"
    accounts = qg.project_accounts(
        qg.parse_log(text),
        cases=None,
        model_accounts={"m1": "shared", "m2": "shared"},
        judge_account="j",
        capacities={},
        margin=1.1,
    )
    assert accounts["shared"].need == 5610                     # m1 的 4620 ＋ m2 的 990
    assert accounts["shared"].used == 1900
    assert len(accounts) == 2                                  # shared + 裁判，不再按模型散开


def test_ceil_tokens_absorbs_float_noise():
    """`900 × 1.1` 在浮点里是 990.0000000000001，取整必须是 990 而不是 991。
    （`4200 × 1.1` 反倒精确等于 4620.0——噪声只挑某些组合出现，所以两种都得钉。）
    """
    assert qg.ceil_tokens(900 * 1.1) == 990
    assert qg.ceil_tokens(4200 * 1.1) == 4620
    assert qg.ceil_tokens(100.5) == 101                        # 真的小数仍然向上进位


def test_verdict_unknown_when_capacity_missing(tmp_path):
    """容量未知就是未知——它绝不能被折算成 OK，那是假安全感。"""
    acc = qg.Account(name="judge", capacity=None, need=5000)
    assert qg.verdict(acc) == "UNKNOWN"


def test_finished_batch_is_not_read_as_unknown(tmp_path, capsys):
    """整批跑完后没有需求可言，容量未知也不该念成 UNKNOWN——那会把「不用再花」读成「不知道够不够」。
    它同时钉住另一件事：已完成的日志仍然要交出实测消耗，不许输出一张空表。
    """
    text = LOG_HEAD + "[10/10] LOW L=llm strict=PASS attempts=1 target_tokens=100 judge_tokens=200 elapsed=1m eta=0m\n"
    assert run(tmp_path, text) == qg.RC_OK
    out = capsys.readouterr().out
    assert "UNKNOWN" not in out
    assert "已无待跑用例" in out and "本批已用 100" in out


def test_verdict_tight_before_insufficient():
    """贴着上限（≥90%）要提前报警，等真超了才停就已经来不及留证据了。"""
    assert qg.verdict(qg.Account(name="a", capacity=1000, need=900)) == "TIGHT"
    assert qg.verdict(qg.Account(name="a", capacity=1000, need=899)) == "OK"
    assert qg.verdict(qg.Account(name="a", capacity=1000, need=1001)) == "INSUFFICIENT"


def test_unknown_capacity_exits_two_and_writes_nothing(tmp_path):
    """没给容量 → rc=2 且不落急停：凭未知停批会误杀能跑完的批次。"""
    signal = tmp_path / "abort.signal"
    rc = run(tmp_path, LOG_HEAD + PROGRESS_3, "--abort-file", str(signal))
    assert rc == qg.RC_UNKNOWN
    assert not signal.exists()


def test_insufficient_capacity_writes_abort_signal(tmp_path):
    signal = tmp_path / "sub" / "abort.signal"
    rc = run(
        tmp_path,
        LOG_HEAD + PROGRESS_3,
        "--capacity", "m1=1000",
        "--judge-account", "j",
        "--capacity", "j=99999999",
        "--abort-file", str(signal),
    )
    assert rc == qg.RC_ABORTED
    text = signal.read_text(encoding="utf-8")
    assert "额度不足" in text and "AQG 额度守卫急停" in text


def test_existing_abort_file_is_not_overwritten(tmp_path):
    """急停文件是共享信号：别的抓手（人工、熔断）先落的原因不能被本轮盖掉。"""
    signal = tmp_path / "abort.signal"
    signal.write_text("人工停批：先查网关", encoding="utf-8")
    rc = run(
        tmp_path,
        LOG_HEAD + PROGRESS_3,
        "--capacity", "m1=1000",
        "--judge-account", "j",
        "--capacity", "j=99999999",
        "--abort-file", str(signal),
    )
    assert rc == qg.RC_ABORTED
    assert signal.read_text(encoding="utf-8") == "人工停批：先查网关"


def test_margin_below_one_is_rejected(tmp_path, capsys):
    """调低余量等于让门禁变松，不是「个人偏好」——直接拒。"""
    rc = run(tmp_path, LOG_HEAD + PROGRESS_3, "--margin", "0.5", "--capacity", "m1=1")
    assert rc == qg.RC_BAD_INPUT
    assert "--margin 不得小于 1" in capsys.readouterr().err


def test_non_integer_capacity_fails_closed(tmp_path, capsys):
    """容量写成 `500万` / `5,000,000` 这种人类习惯时，静默丢弃=当作未知都不够好，必须报错。"""
    rc = run(tmp_path, LOG_HEAD + PROGRESS_3, "--capacity", "m1=5,000,000")
    assert rc == qg.RC_BAD_INPUT
    assert "必须是整数 token" in capsys.readouterr().err


def test_bad_capacity_shape_fails_closed(tmp_path, capsys):
    rc = run(tmp_path, LOG_HEAD + PROGRESS_3, "--capacity", "just-a-name")
    assert rc == qg.RC_BAD_INPUT
    assert "NAME=VALUE" in capsys.readouterr().err


def test_log_without_progress_rows_fails_closed(tmp_path, capsys):
    """日志里没有进度行 → 拒绝凭空外推，更不能报「够」。"""
    rc = run(tmp_path, "批量评测启动 | 批次=t\n啥进度都没有\n")
    assert rc == qg.RC_BAD_INPUT
    assert "无法核算" in capsys.readouterr().err


def test_missing_log_fails_closed(tmp_path, capsys):
    rc = qg.main(["--log", str(tmp_path / "nope.log")])
    assert rc == qg.RC_BAD_INPUT
    assert "日志不存在" in capsys.readouterr().err


def test_stale_log_is_called_out(tmp_path, capsys):
    """看守轮询里日志没推进（评测崩了/写盘滞后）必须说出来，否则同一份数字重复两遍看着像健康。"""
    text = LOG_HEAD + PROGRESS_3
    rc = run(tmp_path, text, "--checks", "2", "--interval", "0")
    assert rc == qg.RC_UNKNOWN          # 容量未知，仍然不构成「够」
    assert "没有推进" in capsys.readouterr().err


def test_guard_never_touches_the_network():
    """本件的设计边界就是「不联网」：现金余额换不成 token，换算率不可核验就不能进判定。
    这条测试存在的意义是——将来有人顺手加个查余额的调用，这里会先红。
    """
    source = Path(qg.__file__).read_text(encoding="utf-8")
    for banned in ("import urllib", "import requests", "import httpx", "import socket", "subprocess"):
        assert banned not in source


def test_negative_checks_or_interval_rejected(tmp_path):
    assert run(tmp_path, LOG_HEAD + PROGRESS_3, "--checks", "-1") == qg.RC_BAD_INPUT
    assert run(tmp_path, LOG_HEAD + PROGRESS_3, "--interval", "-5") == qg.RC_BAD_INPUT
