"""豁免落账工具单测：apply_ledger_exemptions.py 的候选口径、失败关闭与零污染。

纪律来源：含业务逻辑的脚本必须配套单元测试（CONTRIBUTING「提交前检查」）。
覆盖口径：
- dry-run 默认零写入（台账字节不变）；
- 候选 = 待签 Critical ∩ 非现役——现役条目、已签、非 Critical、expired 一律不进；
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
