"""ISACA-C9：声明式检测规则库（detection_rules）——把已观测信号映射成 report-only finding。

差距路线 L96 要求把「错因 / 沙箱违规 / 血缘 / 出口违规」做成**可配置检测规则**、报告按规则聚合。
本模块的前提（对齐纪律 1／6，务必先读）：

1. **不新建任何探测器**。四族信号的判定早已散落在引擎各处并生效——`failure_class` 的
   `fail_reason` 枚举、`tools`/`judge` 记录的 `policy_violations`、`judge` 的 `hitl_mode`、
   `case_lineage.audit_case_lineage` 的 `LINEAGE_*`。这里只做「外置声明式规则 → 既有 code 的
   finding」这一层映射与聚合，不引入任何新判定语义；`rule.finding.code` 应是既有码串。
2. **report-only 同族**：finding 形状与 C06/C07/C12/C13/C17 一致
   `{severity, code, message, subject, sourceRefs, confidence}`（本模块额外带 `rule_id` 作聚合键）。
   只读消费记录，绝不回写 `cases/`／run 产物，不进 `evaluate_gate`、不改通过率／退出码。
3. **失败关闭**：规则文件读不到／顶层非对象／缺 `schema` 或 `rules`／`op` 不在封闭枚举／
   `family` 未知／`severity` 非法／`id` 重复／缺必填字段——一律抛 `DetectionRulesError`，
   绝不拿半套规则默默跑（对空/坏输入造结论正是纪律 6 禁止的）。

`op` 是**封闭枚举**（in/eq/ne/gt/contains/exists），`when.field` 只允许点号取已序列化字段——
规则不能携带任意表达式或正则，否则等于把判据逻辑搬进配置里（不可审计、可被用来放宽门禁）。

格式取 JSON 而非差距路线字面的「YAML」：本仓所有声明式配置（case-lint 豁免、`calibration.json`、
`suite_manifest`、控制矩阵）都用 stdlib `json.load`，且 PyYAML 未在 `requirements.txt` 声明——
引它等于给引擎原语开第一个运行时第三方依赖，违背 C7「只用标准库、不引 jsonschema」立的先例。
口径的绑定要求是「声明式 ＋ 按规则聚合」，JSON 完全满足，故如实登记这一实现选择。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

# 独立 schema，可被 incident_packet / 报告原样携带。
DETECTION_RULES_SCHEMA = "1.0"

# 仓库默认的入库规则文件（相对仓库根，调用方拼绝对路径）。
DEFAULT_RULES_RELPATH = "configs/detection_rules.json"

# 封闭枚举：越界一律失败关闭，防「规则里塞判据逻辑」。
FAMILIES = frozenset({"error_cause", "sandbox", "lineage", "exit_violation"})
OPS = frozenset({"in", "eq", "ne", "gt", "contains", "exists"})
SEVERITIES = frozenset({"error", "warning"})

# 聚合里表示「记录里取不到该标量」的占位，绝不把缺字段当成空字符串冒充事实。
_MISSING = "—"


class DetectionRulesError(ValueError):
    """规则库非法或不可加载——失败关闭，调用方不得忽略。"""


def _resolve(record: dict, dotted: str) -> Tuple[bool, object]:
    """沿点号路径取值，返回 (found, value)。任一段缺失即 found=False，不猜测。"""
    if not dotted:
        return False, None
    node: object = record
    for part in dotted.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return False, None
    return True, node


def _subject_of(record: dict) -> str:
    """finding 主体标识：优先顶层 case_id，再退到 result/trace。取不到用占位。"""
    for path in ("case_id", "result.case_id", "trace.case_id"):
        found, value = _resolve(record, path)
        if found and value not in (None, ""):
            return str(value)
    return _MISSING


def _is_number(value: object) -> bool:
    # bool 是 int 子类，但预算/计数比较里不该把 True 当 1，显式排除。
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _matches(when: dict, record: dict) -> bool:
    """按封闭 op 集判断一条规则是否命中当前记录；取不到的字段一律不命中。"""
    found, value = _resolve(record, str(when.get("field", "")))
    op = when.get("op")
    expected = when.get("value")
    if op == "exists":
        if not found or value is None:
            return False
        if isinstance(value, (list, tuple, dict, str)):
            return len(value) > 0
        return True
    if not found:
        return False
    if op == "in":
        if not isinstance(expected, (list, tuple, set)):
            return False
        return value in expected
    if op == "eq":
        return value == expected
    if op == "ne":
        return value != expected
    if op == "gt":
        return _is_number(value) and _is_number(expected) and value > expected
    if op == "contains":
        if isinstance(value, str):
            return str(expected) in value
        if isinstance(value, (list, tuple, set)):
            return expected in value
        return False
    # op 已在加载期校验过；到这里说明调用方绕过了校验，保守不命中。
    return False


def _render_message(template: str, record: dict) -> str:
    """安全渲染 message：只替换 `{点号路径}` 占位，取不到用 `_MISSING`，不抛 KeyError。"""
    if not template:
        return ""
    out = template
    i = 0
    result_chars: List[str] = []
    while i < len(out):
        if out[i] == "{":
            close = out.find("}", i)
            if close == -1:
                result_chars.append(out[i:])
                break
            key = out[i + 1 : close]
            found, value = _resolve(record, key)
            result_chars.append(_MISSING if not found or value is None else str(value))
            i = close + 1
        else:
            result_chars.append(out[i])
            i += 1
    return "".join(result_chars)


def _validate_rule(raw: object, seen_ids: set) -> Optional[dict]:
    """校验单条规则；非法抛 DetectionRulesError；`enabled=false` 返回 None（跳过但语法须合法）。"""
    if not isinstance(raw, dict):
        raise DetectionRulesError("规则条目必须是对象")
    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise DetectionRulesError("规则缺合法 id")
    if rule_id in seen_ids:
        raise DetectionRulesError(f"规则 id 重复：{rule_id}")
    seen_ids.add(rule_id)

    family = raw.get("family")
    if family not in FAMILIES:
        raise DetectionRulesError(f"规则 {rule_id} 的 family 非法：{family!r}（只允许 {sorted(FAMILIES)}）")

    when = raw.get("when")
    if not isinstance(when, dict):
        raise DetectionRulesError(f"规则 {rule_id} 缺 when 条件对象")
    if not isinstance(when.get("field"), str) or not when.get("field"):
        raise DetectionRulesError(f"规则 {rule_id} 的 when.field 必须是非空字符串")
    op = when.get("op")
    if op not in OPS:
        raise DetectionRulesError(f"规则 {rule_id} 的 op 非法：{op!r}（封闭枚举 {sorted(OPS)}）")
    if op != "exists" and "value" not in when:
        raise DetectionRulesError(f"规则 {rule_id} 的 op={op} 需要 value（exists 除外）")

    finding = raw.get("finding")
    if not isinstance(finding, dict):
        raise DetectionRulesError(f"规则 {rule_id} 缺 finding 对象")
    severity = finding.get("severity")
    if severity not in SEVERITIES:
        raise DetectionRulesError(f"规则 {rule_id} 的 severity 非法：{severity!r}（只 error/warning）")
    code = finding.get("code")
    if not isinstance(code, str) or not code:
        raise DetectionRulesError(f"规则 {rule_id} 的 finding.code 必须是非空字符串（应复用既有码）")

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise DetectionRulesError(f"规则 {rule_id} 的 enabled 必须是布尔")
    if not enabled:
        return None

    source_refs = raw.get("source_refs", [])
    if not isinstance(source_refs, list) or not all(isinstance(ref, str) for ref in source_refs):
        raise DetectionRulesError(f"规则 {rule_id} 的 source_refs 必须是字符串列表")

    return {
        "id": rule_id,
        "family": family,
        "when": {"field": when["field"], "op": op, "value": when.get("value")},
        "code": code,
        "severity": severity,
        "message_template": str(finding.get("message_template", "")),
        "source_refs": list(source_refs),
    }


def load_rules(path: str | Path) -> List[dict]:
    """读并校验规则文件，返回**已启用**规则列表；任何结构问题失败关闭。"""
    target = Path(path)
    if not target.is_file():
        raise DetectionRulesError(f"规则文件不存在：{target}")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:  # 坏 JSON 也是配置不可信
        raise DetectionRulesError(f"规则文件不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise DetectionRulesError("规则文件顶层必须是对象")
    if payload.get("schema") != DETECTION_RULES_SCHEMA:
        raise DetectionRulesError(f"规则文件 schema 期望 {DETECTION_RULES_SCHEMA}，实得 {payload.get('schema')!r}")
    rules_raw = payload.get("rules")
    if not isinstance(rules_raw, list):
        raise DetectionRulesError("规则文件缺 rules 列表")

    seen_ids: set = set()
    rules: List[dict] = []
    for raw in rules_raw:
        rule = _validate_rule(raw, seen_ids)
        if rule is not None:
            rules.append(rule)
    if not rules:
        raise DetectionRulesError("规则文件不含任何启用规则（全被 enabled=false 关掉或空列表）")
    return rules


def _rule_view(rule: dict) -> dict:
    """归一规则取值：既吃 `load_rules` 输出的扁平形，也吃带 `finding` 子对象的原始形。

    不让外部调用方因传了未归一的规则而 KeyError。
    """
    finding = rule.get("finding") if isinstance(rule.get("finding"), dict) else {}
    return {
        "id": rule.get("id", _MISSING),
        "family": rule.get("family", _MISSING),
        "when": rule.get("when", {}),
        "severity": rule.get("severity") or finding.get("severity", _MISSING),
        "code": rule.get("code") or finding.get("code", _MISSING),
        "message_template": rule.get("message_template") or finding.get("message_template", ""),
        "source_refs": rule.get("source_refs", []),
    }


def evaluate_rules(rules: Iterable[dict], records: Iterable[dict]) -> List[dict]:
    """只读地把规则跑在记录集上，产 report-only finding（不改记录、不判定）。

    finding 顺序确定：按记录输入顺序、同记录内按规则输入顺序，便于 diff 与留档。
    """
    findings: List[dict] = []
    views = [_rule_view(rule) for rule in rules]
    for record in records:
        if not isinstance(record, dict):
            continue
        subject = _subject_of(record)
        for rule in views:
            if not _matches(rule["when"], record):
                continue
            findings.append(
                {
                    "severity": rule["severity"],
                    "code": rule["code"],
                    "message": _render_message(rule["message_template"], record),
                    "subject": subject,
                    "sourceRefs": list(rule["source_refs"]),
                    "confidence": "high",
                    "rule_id": rule["id"],
                    "family": rule["family"],
                }
            )
    return findings


def aggregate_by_rule(findings: Iterable[dict]) -> Dict[str, object]:
    """按 rule_id 聚合 finding，出确定性计数表（供报告/incident_packet 展示，不进 gate）。"""
    buckets: Dict[str, dict] = {}
    total = 0
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        total += 1
        rule_id = str(finding.get("rule_id", _MISSING))
        bucket = buckets.setdefault(
            rule_id,
            {
                "rule_id": rule_id,
                "family": str(finding.get("family", _MISSING)),
                "code": str(finding.get("code", _MISSING)),
                "severity": str(finding.get("severity", _MISSING)),
                "count": 0,
                "subjects": set(),
            },
        )
        bucket["count"] += 1
        subject = str(finding.get("subject", _MISSING))
        if subject != _MISSING:
            bucket["subjects"].add(subject)

    rules = [
        {
            "rule_id": bucket["rule_id"],
            "family": bucket["family"],
            "code": bucket["code"],
            "severity": bucket["severity"],
            "count": bucket["count"],
            "subjects": sorted(bucket["subjects"]),
        }
        for bucket in buckets.values()
        if bucket["count"] > 0
    ]
    # 命中多的在前，同数按 rule_id 升序，输出稳定。
    rules.sort(key=lambda item: (-item["count"], item["rule_id"]))
    return {"schema": DETECTION_RULES_SCHEMA, "total_findings": total, "rules": rules}


def rules_digest(path: str | Path, records: Iterable[dict]) -> Dict[str, object]:
    """一步式：加载规则 → 跑记录 → 按规则聚合。给 incident_packet / verify 复用。"""
    rules = load_rules(path)
    findings = evaluate_rules(rules, records)
    return aggregate_by_rule(findings)
