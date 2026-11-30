"""T34 风险台账传播谱系：只记录观察顺序，不推断因果、不参与门禁。"""

from __future__ import annotations

import copy
import hashlib
import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Mapping


def _text(value: object) -> str:
    return str(value or "").strip()


def failure_signature(category: object, fail_reason: object, failure_stage: object) -> str | None:
    """同模型同签名才串联；缺错因时保持未知，不把无关失败聚成传播链。"""
    parts = [_text(category).casefold(), _text(fail_reason).casefold(), _text(failure_stage).casefold()]
    if not parts[0] or not parts[1] or parts[1] in {"none", "null", "unknown", "unlabeled"}:
        return None
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def failure_observation(result: Any, *, run_id: str, batch_id: str, detected_at: str, epoch: str = "") -> dict:
    """把一次可信失败转成可跨期排序的观察记录。"""
    signature = failure_signature(result.category, result.fail_reason, result.failure_stage)
    return {
        "case_id": result.case_id,
        "model": _text(getattr(result, "model", "")),
        "run_id": run_id,
        "batch_id": _text(batch_id) or None,
        "detected_at": detected_at,
        "epoch": epoch,
        "failure_signature": signature,
        "fail_reason": result.fail_reason,
        "failure_stage": result.failure_stage,
        "evidence_span": result.evidence_span,
    }


def _parse_time(value: object) -> datetime | None:
    raw = _text(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    # 仓库历史时间多为本地 naive 时间；统一按 UTC 比较，避免环境时区改变结果。
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _observation_sort_key(node: Mapping[str, Any]) -> tuple:
    observed_at = node["_time"]
    return (
        observed_at is None,
        observed_at or datetime.max,
        _text(node.get("batch_id")),
        _text(node.get("run_id")),
        _text(node.get("case_id")),
        _text(node.get("failure_signature")),
        node["_index"],
    )


def _reference(node: Mapping[str, Any]) -> dict:
    return {
        "case_id": node["case_id"],
        "model": node.get("model") or None,
        "run_id": node.get("run_id") or None,
        "batch_id": node.get("batch_id") or None,
        "detected_at": node.get("detected_at") or None,
        "failure_signature": node["failure_signature"],
    }


def _delay_ms(source: Mapping[str, Any], target: Mapping[str, Any]) -> int | None:
    if source["_time"] is None or target["_time"] is None:
        return None
    return max(0, round((target["_time"] - source["_time"]).total_seconds() * 1000))


def build_ledger_lineage(entries: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, dict], dict]:
    """返回 enriched entries 与汇总；输入不被修改。

    ``derived_from`` 只指向同模型、同失败签名的上一条观察。``propagation.depth``
    是下游观察数；由于每条边连接前一条观察，它同时也是最大传播跳数。
    """
    enriched = copy.deepcopy(dict(entries))
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    entry_nodes: dict[str, list[dict]] = defaultdict(list)
    index = 0
    for entry_key, raw_entry in enriched.items():
        observations = raw_entry.get("failure_observations") or []
        for raw in observations:
            if not isinstance(raw, dict):
                continue
            signature = _text(raw.get("failure_signature"))
            model = _text(raw.get("model") or raw_entry.get("model"))
            case_id = _text(raw.get("case_id") or raw_entry.get("case_id"))
            if not signature or not model or not case_id:
                continue
            node = copy.deepcopy(raw)
            node.update({"case_id": case_id, "model": model, "failure_signature": signature})
            node["_time"] = _parse_time(node.get("detected_at"))
            node["_index"] = index
            node["_entry_key"] = entry_key
            node["_raw"] = raw
            index += 1
            groups[(model, signature)].append(node)
            entry_nodes[entry_key].append(node)

    for nodes in groups.values():
        nodes.sort(key=_observation_sort_key)
        for position, node in enumerate(nodes):
            descendants = nodes[position + 1 :]
            previous = nodes[position - 1] if position else None
            node["derived_from"] = _reference(previous) if previous else None
            downstream_cases = sorted({item["case_id"] for item in descendants})
            downstream_runs = sorted({_text(item.get("run_id")) for item in descendants if _text(item.get("run_id"))})
            downstream_batches = sorted(
                {_text(item.get("batch_id")) for item in descendants if _text(item.get("batch_id"))}
            )
            delays = [_delay_ms(node, item) for item in descendants]
            known_delays = [value for value in delays if value is not None]
            node["propagation"] = {
                "downstream_case_ids": downstream_cases,
                "downstream_run_ids": downstream_runs,
                "downstream_batch_ids": downstream_batches,
                "depth": len(descendants),
                # 最近下游 = 首次可观察传播；跨度 = 到最远下游。
                "detection_delay_ms": known_delays[0] if known_delays else None,
                "propagation_span_ms": known_delays[-1] if known_delays else None,
            }

    observed_entries = 0
    propagated_entries = 0
    max_depth = 0
    for entry_key, entry in enriched.items():
        valid_nodes = sorted(entry_nodes.get(entry_key, []), key=_observation_sort_key)
        for node in valid_nodes:
            node["_raw"]["derived_from"] = node["derived_from"]
            node["_raw"]["propagation"] = node["propagation"]
        if valid_nodes:
            observed_entries += 1
            latest = valid_nodes[-1]
            entry["derived_from"] = latest["derived_from"]
            entry["propagation"] = latest["propagation"]
            if latest["propagation"]["depth"]:
                propagated_entries += 1
            max_depth = max(max_depth, latest["propagation"]["depth"])
        else:
            entry["derived_from"] = None
            entry["propagation"] = {
                "downstream_case_ids": [],
                "downstream_run_ids": [],
                "downstream_batch_ids": [],
                "depth": 0,
                "detection_delay_ms": None,
                "propagation_span_ms": None,
            }

    metrics = {
        "entries": len(enriched),
        "observed_entries": observed_entries,
        "unobserved_entries": len(enriched) - observed_entries,
        "propagated_entries": propagated_entries,
        "chains": len(groups),
        "max_depth": max_depth,
    }
    return enriched, metrics
