import copy
import json
from pathlib import Path

import pytest

from src.engine import detection_rules
from src.engine.detection_rules import (
    DetectionRulesError,
    aggregate_by_rule,
    evaluate_rules,
    load_rules,
    rules_digest,
)
from src.engine.incident_packet import build_incident_packet, render_incident_packet_md

REPO_RULES = Path(__file__).resolve().parent.parent / "configs" / "detection_rules.json"


def _write_rules(tmp_path, payload):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _base_rule(**over):
    rule = {
        "id": "R-TEST",
        "family": "error_cause",
        "when": {"field": "result.fail_reason", "op": "in", "value": ["Step_Budget_Exceeded"]},
        "finding": {"severity": "warning", "code": "Budget_Exceeded", "message_template": "{case_id}:{result.fail_reason}"},
        "source_refs": ["result"],
        "enabled": True,
    }
    rule.update(over)
    return rule


def _payload(rules):
    return {"schema": "1.0", "rules": rules}


def test_repo_rules_file_loads():
    rules = load_rules(REPO_RULES)
    assert len(rules) == 6
    families = {rule["family"] for rule in rules}
    assert families == {"error_cause", "sandbox", "lineage", "exit_violation"}
    # 每条复用既有 code，不是自造判定语义
    codes = {rule["code"] for rule in rules}
    assert {"Policy_Violation", "Schema_Violation", "HITL_Bypassed"} <= codes


def test_missing_file_fails_closed(tmp_path):
    with pytest.raises(DetectionRulesError):
        load_rules(tmp_path / "nope.json")


def test_illegal_op_fails_closed(tmp_path):
    rule = _base_rule(when={"field": "result.fail_reason", "op": "regex", "value": ".*"})
    path = _write_rules(tmp_path, _payload([rule]))
    with pytest.raises(DetectionRulesError, match="op"):
        load_rules(path)


def test_unknown_family_fails_closed(tmp_path):
    path = _write_rules(tmp_path, _payload([_base_rule(family="magic")]))
    with pytest.raises(DetectionRulesError, match="family"):
        load_rules(path)


def test_duplicate_id_fails_closed(tmp_path):
    path = _write_rules(tmp_path, _payload([_base_rule(), _base_rule()]))
    with pytest.raises(DetectionRulesError, match="重复"):
        load_rules(path)


def test_bad_severity_and_empty_enabled_fail_closed(tmp_path):
    with pytest.raises(DetectionRulesError):
        load_rules(_write_rules(tmp_path, _payload([_base_rule(finding={"severity": "info", "code": "X"})])))
    # 全被关掉 → 无启用规则 → 失败关闭
    with pytest.raises(DetectionRulesError):
        load_rules(_write_rules(tmp_path, _payload([_base_rule(enabled=False)])))


def test_evaluate_ops_and_subject():
    rules = [
        _base_rule(),
        {
            "id": "R-SANDBOX",
            "family": "sandbox",
            "when": {"field": "trace.policy_violations", "op": "exists"},
            "finding": {"severity": "warning", "code": "Policy_Violation", "message_template": "命中 {case_id}"},
            "source_refs": ["trace"],
        },
        {
            "id": "R-GT",
            "family": "error_cause",
            "when": {"field": "result.retry_count", "op": "gt", "value": 2},
            "finding": {"severity": "warning", "code": "RetryStorm", "message_template": "{case_id} 重试 {result.retry_count}"},
            "source_refs": ["result"],
        },
    ]
    records = [
        {"case_id": "c1", "result": {"fail_reason": "Step_Budget_Exceeded", "retry_count": 5}},
        {"case_id": "c2", "trace": {"policy_violations": ["rm -rf /"]}, "result": {"fail_reason": "None", "retry_count": 1}},
        {"case_id": "c3", "result": {"fail_reason": "None", "retry_count": 2}},  # gt 边界：2 不 > 2
    ]
    findings = evaluate_rules(rules, records)
    hits = {(f["rule_id"], f["subject"]) for f in findings}
    assert ("R-TEST", "c1") in hits
    assert ("R-SANDBOX", "c2") in hits
    assert ("R-GT", "c1") in hits
    assert ("R-GT", "c3") not in hits  # 边界不命中
    assert ("R-SANDBOX", "c1") not in hits  # c1 无 policy_violations
    # finding 带同族 6 键 + rule_id
    assert {"severity", "code", "message", "subject", "sourceRefs", "confidence", "rule_id"} <= set(findings[0])


def test_aggregate_deterministic_and_sorted():
    findings = [
        {"rule_id": "R-A", "family": "error_cause", "code": "X", "severity": "warning", "subject": "c1"},
        {"rule_id": "R-A", "family": "error_cause", "code": "X", "severity": "warning", "subject": "c2"},
        {"rule_id": "R-B", "family": "sandbox", "code": "Y", "severity": "error", "subject": "c1"},
    ]
    digest = aggregate_by_rule(findings)
    assert digest["total_findings"] == 3
    # R-A count 2 排在 R-B count 1 前
    assert [rule["rule_id"] for rule in digest["rules"]] == ["R-A", "R-B"]
    assert digest["rules"][0]["count"] == 2
    assert digest["rules"][0]["subjects"] == ["c1", "c2"]  # 升序去重
    # 再次聚合结果字节一致（确定性）
    assert json.dumps(digest, sort_keys=True) == json.dumps(aggregate_by_rule(findings), sort_keys=True)


def test_evaluate_is_readonly():
    rules = load_rules(REPO_RULES)
    records = [
        {"case_id": "c1", "result": {"fail_reason": "Step_Budget_Exceeded", "hitl_mode": "bypassed"}, "trace": {"policy_violations": ["x"]}}
    ]
    snapshot = copy.deepcopy(records)
    rules_snapshot = copy.deepcopy(rules)
    evaluate_rules(rules, records)
    assert records == snapshot
    assert rules == rules_snapshot


def test_message_template_missing_path_is_safe():
    rule = {
        "id": "R-T",
        "family": "lineage",
        "when": {"field": "lineage.issue", "op": "eq", "value": "LINEAGE_CYCLE"},
        "finding": {"severity": "warning", "code": "Lineage_Malformed", "message_template": "{case_id}/{lineage.issue}/{nope.deep}"},
    }
    findings = evaluate_rules([rule], [{"lineage": {"issue": "LINEAGE_CYCLE"}}])
    assert len(findings) == 1
    # 取不到的 {nope.deep} 用占位，不抛异常；case_id 取不到也是占位
    assert findings[0]["message"].endswith(detection_rules._MISSING)


def test_incident_packet_integration_backward_compatible(tmp_path):
    run = tmp_path / "run-1"
    run.mkdir()
    rows = [
        {"trace": {"case_id": "b-1", "tool_call_params": []}, "result": {"case_id": "b-1", "passed": False, "strict_passed": False, "fail_reason": "Step_Budget_Exceeded", "risk_level": "high"}},
        {"trace": {"case_id": "b-2", "tool_call_params": []}, "result": {"case_id": "b-2", "passed": True, "strict_passed": True, "fail_reason": "None", "risk_level": "low", "hitl_mode": "escalated"}},
    ]
    (run / "results.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    # 不传规则路径：无 rules_digest，与既有行为一致
    plain = build_incident_packet(run)
    assert plain.get("rules_digest") is None
    before = render_incident_packet_md(plain)
    assert "声明式检测规则聚合" not in before

    # 传规则路径：附聚合段，且只跑全量行（b-1 命中 budget，b-2 escalated 不命中出口族）
    bytes_before = (run / "results.jsonl").read_bytes()
    with_rules = build_incident_packet(run, detection_rules_path=REPO_RULES)
    digest = with_rules["rules_digest"]
    assert digest is not None
    hit_ids = {rule["rule_id"] for rule in digest["rules"]}
    assert "R-CAUSE-BUDGET" in hit_ids
    assert "R-EXIT-BYPASS" not in hit_ids  # b-2 是 escalated，不在 bypassed/silent
    md = render_incident_packet_md(with_rules)
    assert "声明式检测规则聚合" in md
    assert "R-CAUSE-BUDGET" in md
    # 只读：results.jsonl 未被改动
    assert (run / "results.jsonl").read_bytes() == bytes_before
