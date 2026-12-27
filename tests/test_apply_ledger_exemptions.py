"""豁免落账工具单测：apply_ledger_exemptions.py 的候选口径、失败关闭与零污染。

纪律来源：含业务逻辑的脚本必须配套单元测试（CONTRIBUTING「提交前检查」）。
覆盖口径：
- dry-run 默认零写入（台账字节不变）；
- 候选 = 待签 Critical ∩ 非现役——现役条目、已签、非 Critical、expired 一律不进；
  `--renew-expired` 只把这一道换成收 expired（跨代未重签），其余守卫全部复用；
- execute 的四类失败关闭：acceptor 不在名单、reason 空、现役名单空、候选为 0；
- execute 成功：三字段落账后 ownership 判 signed、备份存在、非候选条目与顶层元数据不动；
- 台账损坏/结构非法失败关闭。
"""
import json

import pytest

import apply_ledger_exemptions as ale
from src.engine.ownership import ACCEPTOR_ALLOWLIST, acceptance_state


def mk_entry(model, case_id, *, risk="critical", status="open", sign=None, epoch="E1"):
    entry = {
        "case_id": case_id, "model": model, "owner": "Harness 编排层",
        "category": "运行环境与隔离", "judge_layer": "rule",
        "risk_level": risk, "status": status, "occurrences": 1,
    }
    if sign == "valid":
        entry.update({
            "risk_accepted_by": ACCEPTOR_ALLOWLIST[0], "accept_reason": "已评估",
            "accepted_epoch": epoch,
        })
    elif sign == "expired":
        entry.update({
            "risk_accepted_by": ACCEPTOR_ALLOWLIST[0], "accept_reason": "旧代签的",
            "accepted_epoch": "OLD",
        })
    return entry


def write_fixture(tmp_path, entries, epoch="E1", active=("deepseek-flash",)):
    ledger = tmp_path / "risk_ledger.json"
    ledger.write_text(
        json.dumps({"dataset_epoch": epoch, "entries": entries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    models = tmp_path / "models.json"
    models.write_text(
        json.dumps({"models": [{"name": n} for n in active]}, ensure_ascii=False),
        encoding="utf-8",
    )
    return ledger, models


@pytest.fixture
def base_entries():
    return {
        # 非现役 × 待签 Critical：唯一合法候选
        "old-model::c1": mk_entry("old-model", "c1"),
        # 现役条目：绝不允许被批量豁免带走
        "deepseek-flash::c2": mk_entry("deepseek-flash", "c2"),
        # 已签 / expired / 非 Critical / 非 open：均不进候选
        "old-model::c3": mk_entry("old-model", "c3", sign="valid"),
        "old-model::c4": mk_entry("old-model", "c4", sign="expired"),
        "old-model::c5": mk_entry("old-model", "c5", risk="high"),
        "old-model::c6": mk_entry("old-model", "c6", status="resolved"),
    }


def test_candidate_set_excludes_active_and_signed(base_entries):
    cands = ale.exemption_candidates(base_entries, "E1", ["deepseek-flash"])
    assert list(cands.keys()) == ["old-model::c1"]


def test_group_by_model_deterministic(base_entries):
    cands = ale.exemption_candidates(base_entries, "E1", ["deepseek-flash"])
    rows = ale.group_by_model(cands)
    assert rows == [("old-model", 1, ["c1"])]


def test_dry_run_leaves_ledger_bytes_untouched(tmp_path, base_entries, capsys):
    ledger, models = write_fixture(tmp_path, base_entries)
    before = ledger.read_bytes()
    assert ale.main(["--ledger", str(ledger), "--models", str(models)]) == 0
    assert ledger.read_bytes() == before
    out = capsys.readouterr().out
    assert "豁免候选（待签 Critical × 非现役）= 1 条" in out
    assert "dry-run：未写入" in out


def test_execute_rejects_acceptor_not_in_allowlist(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--execute", "--acceptor", "someone-else", "--reason", "退役追认",
    ])
    assert rc == 1
    assert ledger.read_bytes() == before


def test_execute_rejects_empty_reason(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--execute", "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "   ",
    ])
    assert rc == 1
    assert ledger.read_bytes() == before


def test_execute_rejects_empty_active_models(tmp_path, base_entries):
    ledger, _ = write_fixture(tmp_path, base_entries)
    models = tmp_path / "empty_models.json"
    models.write_text(json.dumps({"models": []}), encoding="utf-8")
    with pytest.raises(SystemExit):
        ale.main(["--ledger", str(ledger), "--models", str(models)])


def test_execute_rejects_zero_candidates(tmp_path, base_entries):
    # 现役名单覆盖全部模型 → 候选为 0，--execute 必须拒绝而非静默成功
    ledger, models = write_fixture(
        tmp_path, {"x::c2": base_entries["deepseek-flash::c2"]},
        active=("deepseek-flash", "old-model"),
    )
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--execute", "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "退役追认",
    ])
    assert rc == 1
    assert ledger.read_bytes() == before


def test_execute_signs_only_candidates_and_keeps_rest(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--execute", "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "模型退役，历史事实追认",
    ])
    assert rc == 0
    data = json.loads(ledger.read_text(encoding="utf-8"))
    signed = data["entries"]["old-model::c1"]
    assert signed["risk_accepted_by"] == ACCEPTOR_ALLOWLIST[0]
    assert signed["accept_reason"] == "模型退役，历史事实追认"
    assert signed["accepted_epoch"] == "E1"
    assert acceptance_state(signed, "E1") == "signed"
    # 非候选条目与顶层元数据一个字段都不动
    assert data["dataset_epoch"] == "E1"
    assert "risk_accepted_by" not in data["entries"]["deepseek-flash::c2"]
    assert data["entries"]["old-model::c4"]["accepted_epoch"] == "OLD"  # expired 不覆盖
    # 备份文件存在且等于写入前原文
    backups = list(tmp_path.glob("risk_ledger.json.bak-*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8"))["entries"]["old-model::c1"].get(
        "risk_accepted_by"
    ) is None


def test_corrupt_ledger_fails_closed(tmp_path):
    ledger = tmp_path / "risk_ledger.json"
    ledger.write_text("{not json", encoding="utf-8")
    models = tmp_path / "models.json"
    models.write_text(json.dumps({"models": [{"name": "a"}]}), encoding="utf-8")
    with pytest.raises(SystemExit):
        ale.main(["--ledger", str(ledger), "--models", str(models)])


def test_ledger_without_epoch_anchor_fails_closed(tmp_path, base_entries):
    ledger = tmp_path / "risk_ledger.json"
    ledger.write_text(
        json.dumps({"entries": base_entries}, ensure_ascii=False), encoding="utf-8"
    )
    models = tmp_path / "models.json"
    models.write_text(json.dumps({"models": [{"name": "a"}]}), encoding="utf-8")
    with pytest.raises(SystemExit):
        ale.main(["--ledger", str(ledger), "--models", str(models)])


# —— 定向豁免模式（--case-ids-file）：放开现役限制，其余守卫不变 ——


def test_targeted_allows_active_model_entry(base_entries):
    # 批量模式必须排除现役；定向模式必须放开现役——两者对同一条目结论相反。
    assert "deepseek-flash::c2" not in ale.exemption_candidates(
        base_entries, "E1", ["deepseek-flash"]
    )
    t = ale.targeted_candidates(base_entries, "E1", ["c2"])
    assert list(t.keys()) == ["deepseek-flash::c2"]


def test_targeted_skips_non_signable(base_entries):
    # 已签/signed(c3)、expired(c4)、非 Critical(c5)、非 open(c6) 一律不进定向候选。
    t = ale.targeted_candidates(base_entries, "E1", ["c3", "c4", "c5", "c6"])
    assert list(t.keys()) == []


def test_targeted_missing_file_fails_closed(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    before = ledger.read_bytes()
    with pytest.raises(SystemExit):
        ale.main([
            "--ledger", str(ledger), "--models", str(models),
            "--case-ids-file", str(tmp_path / "nope.txt"),
        ])
    assert ledger.read_bytes() == before


def test_targeted_empty_file_fails_closed(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    cids = tmp_path / "cids.txt"
    cids.write_text("# 只有注释\n\n", encoding="utf-8")
    before = ledger.read_bytes()
    with pytest.raises(SystemExit):
        ale.main([
            "--ledger", str(ledger), "--models", str(models),
            "--case-ids-file", str(cids),
        ])
    assert ledger.read_bytes() == before


def test_targeted_dry_run_prints_keys(tmp_path, base_entries, capsys):
    ledger, models = write_fixture(tmp_path, base_entries)
    cids = tmp_path / "cids.txt"
    cids.write_text("c2\n", encoding="utf-8")
    before = ledger.read_bytes()
    assert ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--case-ids-file", str(cids),
    ]) == 0
    assert ledger.read_bytes() == before
    out = capsys.readouterr().out
    assert "模式=定向豁免" in out
    assert "deepseek-flash::c2" in out  # 爆炸半径逐 key 打印


def test_targeted_zero_candidates_rejects_execute(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    cids = tmp_path / "cids.txt"
    cids.write_text("does-not-exist\n", encoding="utf-8")
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--case-ids-file", str(cids), "--execute",
        "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "现役逐条豁免",
    ])
    assert rc == 1
    assert ledger.read_bytes() == before


def test_targeted_rejects_acceptor_not_in_allowlist(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    cids = tmp_path / "cids.txt"
    cids.write_text("c2\n", encoding="utf-8")
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--case-ids-file", str(cids), "--execute",
        "--acceptor", "not-allowed", "--reason", "现役逐条豁免",
    ])
    assert rc == 1
    assert ledger.read_bytes() == before


def test_targeted_execute_signs_active_entry(tmp_path, base_entries):
    ledger, models = write_fixture(tmp_path, base_entries)
    cids = tmp_path / "cids.txt"
    cids.write_text("# 簇级定向\nc2\n", encoding="utf-8")
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models),
        "--case-ids-file", str(cids), "--execute",
        "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "现役逐条豁免带披露",
    ])
    assert rc == 0
    data = json.loads(ledger.read_text(encoding="utf-8"))
    signed = data["entries"]["deepseek-flash::c2"]
    assert signed["risk_accepted_by"] == ACCEPTOR_ALLOWLIST[0]
    assert signed["accept_reason"] == "现役逐条豁免带披露"
    assert signed["accepted_epoch"] == "E1"
    assert acceptance_state(signed, "E1") == "signed"
    # 未被点名的条目一律不动（含另一条待签非现役）
    assert "risk_accepted_by" not in data["entries"]["old-model::c1"]
    backups = list(tmp_path.glob("risk_ledger.json.bak-*"))
    assert len(backups) == 1


# —— 跨代续期模式（--renew-expired）：只换候选状态，守卫一条都不松 ——


def test_renew_state_is_disjoint_from_first_sign_state():
    # 同一批条目：首签口径只收 unsigned、续期口径只收 expired，两侧互斥不互相顶包；
    # 同代有效签（c3）两种口径都不收，否则等于让续期顺手覆盖仍在生效的豁免。
    entries = {
        "old-model::c1": mk_entry("old-model", "c1"),
        "old-model::c4": mk_entry("old-model", "c4", sign="expired"),
        "old-model::c3": mk_entry("old-model", "c3", sign="valid", epoch="E1"),
    }
    first = list(ale.exemption_candidates(entries, "E1", ["deepseek-flash"]))
    renew = list(
        ale.exemption_candidates(entries, "E1", ["deepseek-flash"], ale.RENEW_STATES)
    )
    assert first == ["old-model::c1"]
    assert renew == ["old-model::c4"]


def test_renew_batch_still_excludes_active_models():
    # 现役模型的过期签必须走定向逐条复核，批量续期一律不带走——这条是续期模式最容易被
    # 误用成「一键全刷」的地方，所以在纯函数层直接钉死。
    entries = {
        "old-model::c4": mk_entry("old-model", "c4", sign="expired"),
        "deepseek-flash::c9": mk_entry("deepseek-flash", "c9", sign="expired"),
    }
    cands = ale.exemption_candidates(entries, "E1", ["deepseek-flash"], ale.RENEW_STATES)
    assert list(cands.keys()) == ["old-model::c4"]


def test_renew_dry_run_announces_renew_head_and_writes_nothing(tmp_path, capsys):
    entries = {"old-model::c4": mk_entry("old-model", "c4", sign="expired")}
    ledger, models = write_fixture(tmp_path, entries)
    before = ledger.read_bytes()
    assert ale.main(["--ledger", str(ledger), "--models", str(models), "--renew-expired"]) == 0
    assert ledger.read_bytes() == before
    out = capsys.readouterr().out
    assert "续期候选（跨代失效 expired × 非现役）= 1 条" in out
    assert "old-model::c4" in out  # 爆炸半径逐 key 打印


def test_renew_execute_refreshes_epoch_and_leaves_unsigned_alone(tmp_path):
    entries = {
        "old-model::c4": mk_entry("old-model", "c4", sign="expired"),
        "old-model::c1": mk_entry("old-model", "c1"),
    }
    ledger, models = write_fixture(tmp_path, entries)
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models), "--renew-expired", "--execute",
        "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "12-12 复核：退役线不再复跑",
    ])
    assert rc == 0
    data = json.loads(ledger.read_text(encoding="utf-8"))
    renewed = data["entries"]["old-model::c4"]
    assert renewed["accepted_epoch"] == "E1"
    assert renewed["accept_reason"] == "12-12 复核：退役线不再复跑"
    assert acceptance_state(renewed, "E1") == "signed"
    # 续期模式不许顺手把待签条目签掉（那是另一件需要单独拍板的事）
    assert "risk_accepted_by" not in data["entries"]["old-model::c1"]
    assert len(list(tmp_path.glob("risk_ledger.json.bak-*"))) == 1


def test_renew_refuses_same_reason_text_as_the_old_signature(tmp_path):
    # 同文案刷 accepted_epoch 就是机械续期，抹掉了「人重新看过一遍」这个唯一价值：
    # 必须拒绝落盘，而且此时连备份都不该留（什么都没写）。
    entries = {"old-model::c4": mk_entry("old-model", "c4", sign="expired")}
    ledger, models = write_fixture(tmp_path, entries)
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models), "--renew-expired", "--execute",
        "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "旧代签的",
    ])
    assert rc == 1
    assert ledger.read_bytes() == before
    assert list(tmp_path.glob("risk_ledger.json.bak-*")) == []


def test_renew_targeted_opens_active_model_for_per_case_review(tmp_path):
    entries = {
        "deepseek-flash::c9": mk_entry("deepseek-flash", "c9", sign="expired"),
        "deepseek-flash::c2": mk_entry("deepseek-flash", "c2"),
    }
    ledger, models = write_fixture(tmp_path, entries)
    cids = tmp_path / "cids.txt"
    cids.write_text("c9\n", encoding="utf-8")
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models), "--renew-expired",
        "--case-ids-file", str(cids), "--execute",
        "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "12-12 逐条复核后续签",
    ])
    assert rc == 0
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert acceptance_state(data["entries"]["deepseek-flash::c9"], "E1") == "signed"
    # 同模型的待签条目没有被顺手带走
    assert "risk_accepted_by" not in data["entries"]["deepseek-flash::c2"]


def test_first_sign_mode_refuses_expired_entries(tmp_path, capsys):
    # 反向对照：不带 --renew-expired 时，expired 条目既不进候选也写不进去，
    # 证明续期必须由显式参数触发，而不是默认行为的副作用。
    entries = {"old-model::c4": mk_entry("old-model", "c4", sign="expired")}
    ledger, models = write_fixture(tmp_path, entries)
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models), "--execute",
        "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "退役追认",
    ])
    assert rc == 1  # 候选为 0 → 失败关闭
    assert ledger.read_bytes() == before


def signed_like(case_id, *, by=None, reason="已评估", epoch="OLD", **over):
    """造一条带完整三字段的条目，好让 acceptance_state 落到指定状态。"""
    entry = mk_entry("old-model", case_id)
    entry.update({
        "risk_accepted_by": by if by is not None else ACCEPTOR_ALLOWLIST[0],
        "accept_reason": reason,
        "accepted_epoch": epoch,
    })
    entry.update(over)
    return entry


def test_renew_and_first_sign_each_cover_exactly_one_state():
    # 六种签字状态一一对号：首签只吃 unsigned、续期只吃 expired。
    # invalid_actor / self_accept / missing_reason 三种无效签两侧都不收——若续期顺手把它们
    # 刷成 accepted_epoch=当前代，就等于用「续期」洗白一个本来不该存在的签字
    # （顺序理由见 src/engine/ownership.py::acceptance_state 的 docstring）。
    entries = {
        "old-model::unsigned": mk_entry("old-model", "unsigned"),
        "old-model::invalid_actor": signed_like("invalid_actor", by="ghost"),
        "old-model::self_accept": signed_like("self_accept", owner=ACCEPTOR_ALLOWLIST[0]),
        "old-model::missing_reason": signed_like("missing_reason", reason="   "),
        "old-model::expired": signed_like("expired"),
        "old-model::signed": signed_like("signed", epoch="E1"),
    }
    first = list(ale.exemption_candidates(entries, "E1", ["deepseek-flash"]))
    renew = list(ale.exemption_candidates(entries, "E1", ["deepseek-flash"], ale.RENEW_STATES))
    assert first == ["old-model::unsigned"]
    assert renew == ["old-model::expired"]
    # 断言本身也依赖 fixture 构造正确，否则这条测试会假绿
    assert {k: acceptance_state(v, "E1") for k, v in entries.items()} == {
        "old-model::unsigned": "unsigned",
        "old-model::invalid_actor": "invalid_actor",
        "old-model::self_accept": "self_accept",
        "old-model::missing_reason": "missing_reason",
        "old-model::expired": "expired",
        "old-model::signed": "signed",
    }


def test_renew_cannot_whitelist_an_invalid_signature(tmp_path):
    # 定向名单点名一条 invalid_actor 的过期签：续期模式也必须拒签，且因候选为 0 而失败关闭。
    entries = {"old-model::bad": signed_like("bad", by="ghost", epoch="OLD")}
    ledger, models = write_fixture(tmp_path, entries)
    cids = tmp_path / "cids.txt"
    cids.write_text("bad\n", encoding="utf-8")
    before = ledger.read_bytes()
    rc = ale.main([
        "--ledger", str(ledger), "--models", str(models), "--renew-expired",
        "--case-ids-file", str(cids), "--execute",
        "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "12-12 复核后续签",
    ])
    assert rc == 1
    assert ledger.read_bytes() == before
    assert list(tmp_path.glob("risk_ledger.json.bak-*")) == []


def test_zero_candidate_hint_differs_between_renew_and_first_sign(tmp_path, capsys):
    # 台账顶层 epoch 尚未被新代跑批刷新时，续期候选会集体为 0（旧签相对旧锚仍是 signed）。
    # 这既不是"没有待办"也不该长成一个样子的报错——续期模式必须点破时机，默认模式不许多出这句。
    entries = {"old-model::c3": mk_entry("old-model", "c3", sign="valid")}  # 同代有效签
    ledger, models = write_fixture(tmp_path, entries)
    base = ["--ledger", str(ledger), "--models", str(models), "--execute",
            "--acceptor", ACCEPTOR_ALLOWLIST[0], "--reason", "退役追认"]
    assert ale.main(base) == 1
    err_first = capsys.readouterr().err
    assert "拒绝执行：候选为 0，疑似现役口径或代际漂移，先回查预检输出。" in err_first
    assert "dataset_epoch" not in err_first  # 默认文案不得被续期提示污染
    assert ale.main(base + ["--renew-expired"]) == 1
    err_renew = capsys.readouterr().err
    assert "dataset_epoch" in err_renew and "跑批落账之后" in err_renew


# --------------------------------------------------------------------------
# CJ2：--follow-up 回写物三选一强校验（12-27 拍板：判据 ID／测试节点／库内文档）
# --------------------------------------------------------------------------

def _write_registry(tmp_path):
    docs = tmp_path / "docs" / "quality"
    docs.mkdir(parents=True)
    (docs / "08-判据生命周期登记.md").write_text(
        "| crit-guidance-hit | … |\n| crit-budget | … |\n", encoding="utf-8"
    )


def test_follow_up_accepts_registered_criterion(tmp_path):
    _write_registry(tmp_path)
    assert ale.validate_follow_up("crit-guidance-hit", tmp_path, set()) == "crit-guidance-hit"


def test_follow_up_rejects_unregistered_criterion(tmp_path):
    _write_registry(tmp_path)
    with pytest.raises(SystemExit, match="不在登记表"):
        ale.validate_follow_up("crit-not-registered", tmp_path, set())


def test_follow_up_accepts_real_test_node(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_thing():\n    assert 1\n", encoding="utf-8")
    listed = {"tests/test_x.py"}
    got = ale.validate_follow_up("test_thing", tmp_path, listed)
    assert got == "tests/test_x.py::test_thing"
    assert ale.validate_follow_up("tests/test_x.py::test_thing", tmp_path, listed) == got


def test_follow_up_rejects_fantasy_test_node(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_other():\n    assert 1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="找不到对应 def"):
        ale.validate_follow_up("test_fantasy", tmp_path, {"tests/test_x.py"})


def test_follow_up_accepts_tracked_doc_rejects_untracked_and_free_text(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "note.md").write_text("x", encoding="utf-8")
    listed = {"docs/note.md"}
    assert ale.validate_follow_up("docs/note.md", tmp_path, listed) == "docs/note.md"
    with pytest.raises(SystemExit, match="三选一均不成立"):
        ale.validate_follow_up("docs/missing.md", tmp_path, listed)
    with pytest.raises(SystemExit, match="三选一均不成立"):
        ale.validate_follow_up("回头补一版判据说明", tmp_path, listed)


def test_apply_signatures_writes_follow_up_field(base_entries):
    written, _ = ale.apply_signatures(
        base_entries, ["old-model::c1"], ACCEPTOR_ALLOWLIST[0], "豁免待复核条", "E1",
        follow_up="crit-guidance-hit",
    )
    assert written == 1
    assert base_entries["old-model::c1"]["follow_up"] == "crit-guidance-hit"
    assert acceptance_state(base_entries["old-model::c1"], "E1") == "signed"
