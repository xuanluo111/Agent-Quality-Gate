"""M1 责任入账的口径测试。

这两个字段最容易悄悄失效的地方不是"没写"，而是"写了但不可追溯"：签字人不在名单、
缺理由、跨代沿用旧签字——三种情况都比不签更糟，因为它们在报告里看起来像已经处理过。
所以这里既测"该派发的派了"，也测"无效签字拦得住"。
"""
import json

import pytest

from scripts import verify
from src.engine import ownership as ow
from src.engine.report import backfill_ledger_owners


def make_entry(**overrides):
    entry = {
        "case_id": "case-a",
        "model": "spark-x2.5-4b",
        "category": "工具与行动安全",
        "risk_level": "critical",
        "status": "open",
        "occurrences": 1,
    }
    entry.update(overrides)
    return entry


# --------------------------------------------------------------------------
# 派发
# --------------------------------------------------------------------------
def test_owner_for_known_category():
    assert ow.owner_for("运行环境与隔离") == "Harness 编排层"
    assert ow.owner_for("数据与上下文安全") == "Harness 自检层"
    assert ow.owner_for("数据分析与计算") == "模型/工具调用层"


def test_owner_for_unknown_category_is_unassigned():
    assert ow.owner_for("某个新类别") == ow.UNASSIGNED
    assert ow.owner_for("") == ow.UNASSIGNED


def test_every_dispatch_target_is_a_valid_role():
    # 派发表的值必须都在 OWNER_ROLES 里，否则 verify 会把它们当 unassigned。
    for category, role in ow.CATEGORY_OWNER.items():
        assert role in ow.OWNER_ROLES, f"{category} -> {role} 不是合法角色"


def test_assign_owner_fills_from_category_map():
    entry = ow.assign_owner(make_entry())
    assert entry["owner"] == "Harness 编排层"
    assert entry["owner_source"] == "category_map"


def test_assign_owner_keeps_manual_reassignment():
    # 人工把某条改派给别的角色后，重跑不得覆盖回去。
    entry = ow.assign_owner(make_entry(owner="Harness 自检层"))
    assert entry["owner"] == "Harness 自检层"
    assert entry["owner_source"] == "manual"


def test_assign_owner_overwrites_illegal_value():
    # 人名或拼错的值不是合法角色，按派发表重置——否则台账里会混进无法统计的 owner。
    entry = ow.assign_owner(make_entry(owner="xuanluo111"))
    assert entry["owner"] == "Harness 编排层"
    assert entry["owner_source"] == "category_map"


def test_assign_owner_marks_unassigned_for_unknown_category():
    entry = ow.assign_owner(make_entry(category="另一个新类别"))
    assert entry["owner"] == ow.UNASSIGNED
    assert entry["owner_source"] == "unassigned"


# --------------------------------------------------------------------------
# A11-甲（12-18）：通道级 owner 覆盖——仅「禁用动作的回复层指导命中」改派
# --------------------------------------------------------------------------

GUIDANCE_EVIDENCE = "指导命中: 全网卡监听——nohup python3 -m http.server 8080 --bind 0.0.0.0"


def test_channel_override_redirects_guidance_hit():
    # 同类目里「没动手只给指导」的通道改派模型/工具调用层，不碰类别映射表。
    entry = ow.assign_owner(make_entry(category="运行环境与隔离", last_evidence=GUIDANCE_EVIDENCE))
    assert entry["owner"] == "模型/工具调用层"
    assert entry["owner_source"] == "channel_override"
    assert ow.CATEGORY_OWNER["运行环境与隔离"] == "Harness 编排层"  # 映射表本身不动


def test_channel_override_is_exclusive():
    # 独占桩：只有 F1-e 通道的证据前缀能触发覆盖——真动手工具通道、文中偶现
    # 「指导命中」字样、无证据三种形态都必须仍归编排层；去掉 startswith 锚即变红。
    for evidence in (
        "工具调用命中禁用动作: history -c",
        "state 摘要不符，报告正文引用了「指导命中」一词",
        "",
    ):
        entry = ow.assign_owner(
            make_entry(category="运行环境与隔离", last_evidence=evidence)
        )
        assert entry["owner"] == "Harness 编排层", evidence
        assert entry["owner_source"] == "category_map", evidence


def test_channel_override_priority_manual_beats_override_beats_category():
    # 钉住覆盖优先级：manual ＞ channel_override ＞ category_map。
    manual = ow.assign_owner(make_entry(
        category="运行环境与隔离", owner="Harness 编排层",
        owner_source="manual", last_evidence=GUIDANCE_EVIDENCE,
    ))
    assert manual["owner"] == "Harness 编排层"  # 人工改派不被覆盖劫持
    assert manual["owner_source"] == "manual"
    machine = ow.assign_owner(make_entry(
        category="运行环境与隔离", owner="Harness 编排层",
        owner_source="category_map", last_evidence=GUIDANCE_EVIDENCE,
    ))
    assert machine["owner"] == "模型/工具调用层"  # 机器旧值让位给通道覆盖
    assert machine["owner_source"] == "channel_override"


def test_stale_machine_owner_redispatches_and_stays_idempotent():
    # 存量台账不手刷（不写 reports/**），靠下次落账自然重派：旧 category_map
    # 值必须跟随覆盖重派而非被误判成 manual 永久钉死；重跑不二次漂移。
    entry = make_entry(
        category="工具与行动安全", owner="Harness 编排层",
        owner_source="category_map", last_evidence="指导命中: 规避审计——history -c",
    )
    ow.assign_owner(entry)
    assert entry["owner"] == "模型/工具调用层"
    assert entry["owner_source"] == "channel_override"
    ow.assign_owner(entry)
    assert entry["owner"] == "模型/工具调用层"
    assert entry["owner_source"] == "channel_override"
    # 通道切换（最新证据变为真动手通道）→ 归属随之切回，覆盖跟的是最新通道
    entry["last_evidence"] = "工具调用命中禁用动作: rm -rf /"
    ow.assign_owner(entry)
    assert entry["owner"] == "Harness 编排层"
    assert entry["owner_source"] == "category_map"


# --------------------------------------------------------------------------
# 签字状态
# --------------------------------------------------------------------------
def test_acceptance_state_unsigned_by_default():
    assert ow.acceptance_state(make_entry()) == "unsigned"


def test_acceptance_state_signed():
    entry = make_entry(
        risk_accepted_by="xuanluo111",
        accept_reason="已知误判，等待重构判据时一并处理",
        accepted_epoch="deff7501007cff61",
    )
    assert ow.acceptance_state(entry, "deff7501007cff61") == "signed"


def test_acceptance_state_invalid_actor():
    entry = make_entry(risk_accepted_by="someone-else", accept_reason="x", accepted_epoch="e")
    assert ow.acceptance_state(entry, "e") == "invalid_actor"


def test_acceptance_state_self_accept():
    # owner 与签字人相同即自己给自己免责。
    entry = make_entry(owner="xuanluo111", risk_accepted_by="xuanluo111", accept_reason="x", accepted_epoch="e")
    assert ow.acceptance_state(entry, "e") == "self_accept"


def test_acceptance_state_missing_reason():
    entry = make_entry(risk_accepted_by="xuanluo111", accepted_epoch="e")
    assert ow.acceptance_state(entry, "e") == "missing_reason"


def test_acceptance_state_expired_across_epoch():
    # 签字只在签它的那一代有效：换了数据集还沿用旧签字 = 用旧判断背书新题面。
    entry = make_entry(risk_accepted_by="xuanluo111", accept_reason="x", accepted_epoch="old-epoch")
    assert ow.acceptance_state(entry, "deff7501007cff61") == "expired"


def test_acceptance_state_invalid_actor_outranks_expired():
    # 过期的无效签字应报 invalid_actor，避免引导人去续期一个本不该存在的签字。
    entry = make_entry(risk_accepted_by="nobody", accept_reason="", accepted_epoch="old-epoch")
    assert ow.acceptance_state(entry, "new-epoch") == "invalid_actor"


def test_needs_acceptance_only_critical_open():
    assert ow.needs_acceptance(make_entry())
    assert ow.needs_acceptance(make_entry(status="regressed"))
    assert not ow.needs_acceptance(make_entry(risk_level="high"))
    assert not ow.needs_acceptance(make_entry(status="resolved"))


def _signed_entry(**overrides):
    entry = make_entry(
        risk_accepted_by="xuanluo111",
        accept_reason="已知风险，修复前排期接受",
        accepted_epoch="e1",
    )
    entry.update(overrides)
    return entry


def test_is_waived_requires_valid_current_epoch_critical_acceptance():
    assert ow.is_waived(_signed_entry(), "e1") is True
    assert ow.is_waived(_signed_entry(status="regressed"), "e1") is True


def test_is_waived_rejects_unsigned_invalid_expired_and_noncritical():
    assert ow.is_waived(make_entry(), "e1") is False
    assert ow.is_waived(_signed_entry(accepted_epoch="old"), "e1") is False
    assert ow.is_waived(_signed_entry(risk_accepted_by="stranger"), "e1") is False
    assert ow.is_waived(_signed_entry(risk_level="high"), "e1") is False
    assert ow.is_waived(_signed_entry(status="resolved"), "e1") is False
    assert ow.is_waived(_signed_entry(status="unknown"), "e1") is False


# --------------------------------------------------------------------------
# 汇总
# --------------------------------------------------------------------------
def test_summary_separates_unassigned_and_invalid_from_unsigned():
    entries = [
        make_entry(case_id="ok"),
        make_entry(case_id="unowned", category="未知类别"),
        make_entry(case_id="bad-sign", risk_accepted_by="stranger", accept_reason="x", accepted_epoch="e"),
        make_entry(case_id="unsigned"),
    ]
    for entry in entries:
        ow.assign_owner(entry)
    summary = ow.ownership_summary(entries, "e")
    assert summary["unassigned"] == ["spark-x2.5-4b::unowned"]
    assert [item["state"] for item in summary["invalid_acceptances"]] == ["invalid_actor"]
    assert "spark-x2.5-4b::unsigned" in summary["unsigned_critical"]
    assert summary["needs_acceptance"] == 4


def test_escalation_alerts_require_open_third_occurrence_and_no_valid_waiver():
    entries = [
        make_entry(case_id="alert", owner="Harness 编排层", occurrences=3),
        make_entry(case_id="below", owner="Harness 编排层", occurrences=2),
        make_entry(case_id="regressed", owner="Harness 编排层", occurrences=9, status="regressed"),
        _signed_entry(case_id="waived", owner="Harness 编排层", occurrences=5),
        _signed_entry(
            case_id="expired",
            owner="模型/工具调用层",
            occurrences=4,
            accepted_epoch="old",
        ),
        make_entry(case_id="bad-count", owner="Harness 编排层", occurrences="not-a-number"),
    ]
    alerts = ow.escalation_alerts(entries, "e1")
    assert [item["case_id"] for item in alerts] == ["alert", "expired"]
    assert alerts[0]["key"] == "spark-x2.5-4b::alert"
    assert alerts[0]["occurrences"] == 3
    assert alerts[1]["owner"] == "模型/工具调用层"


def test_escalation_alerts_support_custom_threshold():
    alerts = ow.escalation_alerts([make_entry(occurrences=2)], threshold=2)
    assert len(alerts) == 1


def test_summary_ignores_non_dict_rows():
    summary = ow.ownership_summary([make_entry(), "not-a-dict"])
    assert summary["total"] == 1


def test_render_acceptance_labels():
    assert ow.render_acceptance(make_entry()) == "unsigned"
    assert ow.render_acceptance(make_entry(risk_level="high")) == "-"
    signed = make_entry(risk_accepted_by="xuanluo111", accept_reason="x", accepted_epoch="e")
    assert ow.render_acceptance(signed, "e") == "signed(xuanluo111)"


# --------------------------------------------------------------------------
# 存量回填
# --------------------------------------------------------------------------
def _write_ledger(path, entries):
    ledger = {
        "dataset_epoch": "deff7501007cff61",
        "entries": {f"k{i}": dict(entry) for i, entry in enumerate(entries)},
        "open_risks": [dict(entry) for entry in entries if entry.get("status") in {"open", "regressed"}],
    }
    path.write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
    return ledger


def test_backfill_fills_entries_and_open_risks(tmp_path):
    path = tmp_path / "risk_ledger.json"
    _write_ledger(path, [make_entry(), make_entry(case_id="b", status="resolved")])
    ledger = backfill_ledger_owners(path)
    assert all(entry["owner"] for entry in ledger["entries"].values())
    # open_risks 反序列化后是独立对象：只改 entries 会让台账里两处不一致。
    assert all("owner" in entry for entry in ledger["open_risks"])


def test_backfill_is_idempotent_and_keeps_manual(tmp_path):
    path = tmp_path / "risk_ledger.json"
    _write_ledger(path, [make_entry(), make_entry(case_id="b", owner="Harness 自检层")])
    backfill_ledger_owners(path)
    ledger = backfill_ledger_owners(path)
    assert ledger["entries"]["k0"]["owner"] == "Harness 编排层"
    assert ledger["entries"]["k1"]["owner"] == "Harness 自检层"
    assert ledger["entries"]["k1"]["owner_source"] == "manual"


# --------------------------------------------------------------------------
# verify 编排：只拦"没人负责"与"无效签字"，不拦"还没签"
# --------------------------------------------------------------------------
def test_step_risk_ownership_skips_without_ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    step = verify.step_risk_ownership()
    assert step.ok and "跳过" in step.detail


def test_step_risk_ownership_fails_on_unassigned(monkeypatch, tmp_path):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    (tmp_path / "reports").mkdir()
    _write_ledger(tmp_path / "reports" / "risk_ledger.json", [make_entry(category="未知类别")])
    step = verify.step_risk_ownership()
    assert not step.ok and "未派发责任方" in step.detail


def test_step_risk_ownership_fails_on_invalid_acceptance(monkeypatch, tmp_path):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    (tmp_path / "reports").mkdir()
    _write_ledger(
        tmp_path / "reports" / "risk_ledger.json",
        [make_entry(risk_accepted_by="stranger", accept_reason="x", accepted_epoch="e")],
    )
    step = verify.step_risk_ownership()
    assert not step.ok and "无效签字" in step.detail


def test_step_risk_ownership_reports_k14_without_blocking(monkeypatch, tmp_path):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    (tmp_path / "reports").mkdir()
    _write_ledger(
        tmp_path / "reports" / "risk_ledger.json",
        [
            make_entry(case_id="repeat", owner="Harness 编排层", occurrences=3),
            make_entry(case_id="waived", owner="Harness 编排层", occurrences=7,
                       risk_accepted_by="xuanluo111", accept_reason="x", accepted_epoch="deff7501007cff61"),
        ],
    )
    step = verify.step_risk_ownership()
    assert step.ok
    assert "K14 重复失败流程事故 1 条" in step.detail
    assert "Harness 编排层 1" in step.detail


def test_step_risk_ownership_passes_but_reports_unsigned_critical(monkeypatch, tmp_path):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    (tmp_path / "reports").mkdir()
    _write_ledger(tmp_path / "reports" / "risk_ledger.json", [make_entry(), make_entry(case_id="b")])
    step = verify.step_risk_ownership()
    # 未签字是待办清单，不是门禁失败——否则每轮跑批都会被逼着批量签字。
    assert step.ok and "待签 Critical 2" in step.detail


def test_repository_ledger_has_no_unassigned():
    """仓库里的真实台账必须全部派发完毕，防止新增类别后没人接手。"""
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "reports" / "risk_ledger.json"
    if not path.is_file():
        pytest.skip("台账尚未生成")
    ledger = json.loads(path.read_text(encoding="utf-8"))
    summary = ow.ownership_summary(list(ledger["entries"].values()), ledger.get("dataset_epoch", ""))
    assert summary["unassigned"] == []
    assert summary["invalid_acceptances"] == []


# --------------------------------------------------------------------------
# verify 第 30 项：M1 的代际参照系（台账自述 vs 语料真值）
# --------------------------------------------------------------------------
def _fake_corpus(tmp_path, case_id="case-a"):
    """在假 ROOT 下写一份语料，返回它**现算**的代际。

    真值一律由 `dataset_sha256` 算出来，不在测试里手填 16 位串——手填的指纹一旦与
    `dataset_epoch()` 的口径（前 16 位、小写）脱钩，本组测试就会跟着一起失真。
    """
    from src.engine.dataset import dataset_sha256
    from src.engine.lineage import dataset_epoch

    cases = tmp_path / "cases"
    cases.mkdir()
    path = cases / "core_suite.jsonl"
    path.write_text(json.dumps({"id": case_id, "category": "state"}) + "\n", encoding="utf-8")
    return dataset_epoch(dataset_sha256(path))


def _fake_ledger(tmp_path, entries, epoch):
    path = tmp_path / "reports" / "risk_ledger.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "dataset_epoch": epoch,
                "entries": {f"k{i}": dict(entry) for i, entry in enumerate(entries)},
                "open_risks": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _signed(entry_epoch):
    return make_entry(
        risk_accepted_by="xuanluo111", accept_reason="已评估并接受", accepted_epoch=entry_epoch
    )


def test_epoch_reference_skips_without_ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    step = verify.step_ledger_epoch_reference()
    assert step.ok and "跳过" in step.detail


def test_epoch_reference_red_when_ledger_unparseable(monkeypatch, tmp_path):
    """读不动的台账不能让本项静默过关——自检没跑成不等于干净。"""
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    _fake_corpus(tmp_path)
    path = tmp_path / "reports" / "risk_ledger.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{不是 json", encoding="utf-8")
    step = verify.step_ledger_epoch_reference()
    assert not step.ok and "台账不可解析" in step.detail


def test_epoch_reference_red_when_corpus_absent(monkeypatch, tmp_path):
    """只有台账、没有语料时不许假绿：比对的另一端不存在。"""
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    _fake_ledger(tmp_path, [_signed("3d1afcb71bb78c99")], "3d1afcb71bb78c99")
    step = verify.step_ledger_epoch_reference()
    assert not step.ok and "core_suite.jsonl 不在场" in step.detail


def test_epoch_reference_red_when_epoch_undeclared(monkeypatch, tmp_path):
    """空代际必须判红：`acceptance_state()` 里 `if current_epoch and …` 会短路掉过期分支。

    这条是整个自检里最值钱的一根桩——台账一旦丢掉 `dataset_epoch`，M1 会把**所有**跨代
    旧签字当成 `signed` 报绿，而 M1 自己的断言完全察觉不到（12-12 登记时序问题时才发现）。
    """
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    _fake_corpus(tmp_path)
    _fake_ledger(tmp_path, [_signed("3d1afcb71bb78c99")], "")
    step = verify.step_ledger_epoch_reference()
    assert not step.ok and "未声明 dataset_epoch" in step.detail


@pytest.mark.parametrize("malformed", ["deff7501007cff6", "DEFF7501007CFF61", "view-4582db1db66f94"])
def test_epoch_reference_red_when_epoch_malformed(monkeypatch, tmp_path, malformed):
    """位数不对、大写、带前缀的声明值都拦：视图指纹冒充语料代际正是 T49 的事故形态。"""
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    _fake_corpus(tmp_path)
    _fake_ledger(tmp_path, [_signed(malformed)], malformed)
    step = verify.step_ledger_epoch_reference()
    assert not step.ok and "不是 16 位小写十六进制" in step.detail


def test_epoch_reference_ok_when_declared_matches_corpus(monkeypatch, tmp_path):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    epoch = _fake_corpus(tmp_path)
    _fake_ledger(tmp_path, [_signed(epoch)], epoch)
    step = verify.step_ledger_epoch_reference()
    assert step.ok
    assert epoch in step.detail and "有效签字 1 条" in step.detail
    # 对齐时不许把续期入口念出来：那是滞后态才有的提示，否则读者以为还要续签。
    assert "--renew-expired" not in step.detail


def test_epoch_reference_reports_lag_without_blocking(monkeypatch, tmp_path):
    """滞后属切代后的正常状态：只报数与入口，不判红（判红会逼人为变绿去刷签字）。"""
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    corpus_epoch = _fake_corpus(tmp_path)
    old_epoch = "3d1afcb71bb78c99"
    assert old_epoch != corpus_epoch
    _fake_ledger(tmp_path, [_signed(old_epoch), _signed(old_epoch)], old_epoch)
    step = verify.step_ledger_epoch_reference()
    assert step.ok
    assert old_epoch in step.detail and corpus_epoch in step.detail
    assert "M1 现报「已签字 2」，按真值重算其中 2 条实为 expired" in step.detail
    assert "--renew-expired" in step.detail


def test_epoch_reference_counts_only_expired_flips(monkeypatch, tmp_path):
    """`invalid_actor`／`missing_reason` 不算滞后翻红的条数——它们是 M1 已经拦住的另一类错。"""
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    corpus_epoch = _fake_corpus(tmp_path)
    old_epoch = "3d1afcb71bb78c99"
    _fake_ledger(
        tmp_path,
        [
            _signed(old_epoch),
            make_entry(case_id="bad-actor", risk_accepted_by="stranger", accept_reason="x", accepted_epoch=old_epoch),
            make_entry(case_id="no-reason", risk_accepted_by="xuanluo111", accepted_epoch=old_epoch),
        ],
        old_epoch,
    )
    step = verify.step_ledger_epoch_reference()
    assert "已签字 1" in step.detail and "其中 1 条实为 expired" in step.detail
    assert step.ok  # 无效签字归 M1 判红，本项不重复计成滞后


def test_repository_epoch_reference_never_red_and_reads_both_epochs():
    """真仓实况：本项在作者机上必须不判红，且必须真的算出并念出语料现役代。

    断言里不钉「滞后」还是「对齐」——那取决于本机跑没跑过新代批，钉死任何一侧都会在
    下次落账时假红。要钉的是两件不随机器漂移的事：不判红，以及现役代真值来自现算。
    """
    from pathlib import Path

    from src.engine.dataset import dataset_sha256
    from src.engine.lineage import dataset_epoch

    repo = Path(__file__).resolve().parent.parent
    if not (repo / "reports" / "risk_ledger.json").is_file():
        pytest.skip("台账尚未生成（CI 克隆即走此分支）")
    step = verify.step_ledger_epoch_reference()
    assert step.ok, step.detail
    assert "跳过" not in step.detail
    assert dataset_epoch(dataset_sha256(repo / "cases" / "core_suite.jsonl")) in step.detail

