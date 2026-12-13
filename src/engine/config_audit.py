"""C06 静态配置审计：只读取值，不解析密钥、不联网、不改变评测门禁。

证据定位统一使用 ``path#/json/pointer``；RunConfig 使用 ``src/config.py#RunConfig``。
输出只保留配置值的安全子集，密钥字段永不进入 finding 或 JSON。
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from src.engine.gate import kappa_authority
from src.engine.lineage import dataset_epoch, normalize_epoch

SCHEMA_VERSION = "1.0"
SECRET_KEYS = ("api_key", "judge_api_key", "local_api_key")
_SEVERITIES = ("error", "warning", "info")
_MISSING = object()

# C07：约束文件——门禁口径所依赖、被改写即须人工复核的文件集合（非其配置值）。
CONSTRAINT_FILES = ("models.json", "cases/suite_manifest.json", "requirements.lock")
CONFIG_WRITE_CODE = "CONFIG_WRITE_DETECTED"


def _ref(path: str, pointer: str = "") -> str:
    return f"{path}#{pointer}"


def _finding(severity: str, code: str, message: str, subject: str, refs: list[str],
             confidence: str = "high", evidence: Any = None, disposition: str | None = None) -> dict:
    item = {
        "severity": severity,
        "code": code,
        "message": message,
        "subject": subject,
        "sourceRefs": refs,
        "confidence": confidence,
    }
    if disposition is not None:
        item["disposition"] = disposition
    if evidence is not None:
        item["evidence"] = evidence
    return item


def _endpoint_issue(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return "missing"
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return "invalid"
        if parsed.username is not None or parsed.password is not None:
            return "embedded_credentials"
    except ValueError:
        return "invalid"
    return ""


def _endpoint_label(value: Any) -> str:
    try:
        parsed = urlsplit(str(value))
        # 只输出 scheme/host/port，绝不回显 userinfo、query 或 fragment。
        return parsed.hostname or "invalid-endpoint"
    except ValueError:
        return "invalid-endpoint"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def audit_config_values(values: dict, source: str, root: Path | None = None,
                         check_paths: bool = True) -> list[dict]:
    findings: list[dict] = []
    ref = lambda field: _ref(source, f"/{field}")

    def add(severity, code, message, field, **kwargs):
        findings.append(_finding(severity, code, message, field, [ref(field)], **kwargs))

    for field in ("model", "base_url", "api_key"):
        if not values.get(field):
            if not values.get("dry_run") and not values.get("agent_trace"):
                add("error", "RUN_ENDPOINT_MISSING", f"正式运行缺少 {field}", field)
    for field in ("judge_model", "judge_base_url", "judge_api_key"):
        if not values.get(field):
            add("error", "JUDGE_ENDPOINT_MISSING", f"裁判配置缺少 {field}", field)
    for field in ("base_url", "judge_base_url"):
        if values.get(field):
            issue = _endpoint_issue(values[field])
            if issue == "embedded_credentials":
                add("error", "ENDPOINT_CREDENTIALS", f"{field} 内嵌了认证信息，请移到密钥环境变量", field)
            elif issue == "invalid":
                add("error", "ENDPOINT_INVALID", f"{field} 不是合法的 HTTP(S) 端点", field)

    same_source = values.get("judge_model") == values.get("model") and values.get("judge_base_url") == values.get("base_url")
    if same_source and values.get("model"):
        add("warning", "JUDGE_SAME_AS_SUT", "裁判与被测模型同源，能力结论存在独立性风险", "judge_model",
            evidence={"model": values.get("model"), "endpoint": _endpoint_label(values.get("base_url"))})
    kappa = values.get("judge_kappa")
    if kappa is None:
        add("warning", "KAPPA_UNVERIFIED", "未提供 judge_kappa，能力类判据权限为 unverified", "judge_kappa",
            evidence={"authority": "unverified"})
    elif not _is_number(kappa) or not math.isfinite(kappa) or not -1 <= kappa <= 1:
        add("error", "KAPPA_INVALID", "judge_kappa 必须是 [-1, 1] 内的有限数", "judge_kappa")
    else:
        authority = kappa_authority(kappa)
        if authority == "untrusted":
            add("warning", "KAPPA_UNTRUSTED", "judge_kappa 低于 0.60，能力结论按现有门禁判 invalid", "judge_kappa",
                evidence={"authority": authority})
        elif authority == "report":
            add("info", "KAPPA_REPORT_ONLY", "judge_kappa 权限为 report，能力类判据只报告不阻断", "judge_kappa",
                evidence={"authority": authority})

    for field, minimum in (("workers", 1), ("judge_samples", 1), ("repeat", 1)):
        value = values.get(field)
        if value is not None and (not _is_number(value) or not math.isfinite(value) or value < minimum):
            add("error", "CONFIG_RANGE_INVALID", f"{field} 必须是 >= {minimum} 的有限数", field)
    limit = values.get("limit")
    if limit is not None and (not _is_number(limit) or not math.isfinite(limit) or limit < 0):
        add("error", "CONFIG_RANGE_INVALID", "limit 必须是非负有限数", "limit")
    valid_rate = values.get("min_valid_rate")
    if valid_rate is not None and (not _is_number(valid_rate) or not math.isfinite(valid_rate) or not 0 <= valid_rate <= 100):
        add("error", "CONFIG_RANGE_INVALID", "min_valid_rate 必须在 0-100 之间", "min_valid_rate")

    if values.get("provenance_enabled") is False:
        add("warning", "PROVENANCE_DISABLED", "血缘校验已关闭，报告不得宣称参数来源已审计", "provenance_enabled")
    if values.get("publish") is False:
        add("info", "PUBLISH_DISABLED", "本轮配置不发布共享报告与台账", "publish")
    if values.get("window_manifest") and values.get("window", -1) < 0:
        add("error", "WINDOW_PAIR_INVALID", "配置了 window_manifest 但未给出有效 window", "window")
    if values.get("window", -1) >= 0 and not values.get("window_manifest"):
        add("error", "WINDOW_PAIR_INVALID", "配置了 window 但缺少 window_manifest", "window_manifest")
    if check_paths and root is not None:
        for field in ("dataset", "agent_trace", "window_manifest"):
            value = values.get(field)
            if value and not (root / str(value)).is_file():
                add("error", "CONFIG_PATH_MISSING", f"{field} 指向的文件不存在", field)
    return findings


def audit_run_config(config: Any, root: str | Path | None = None, check_paths: bool = True) -> list[dict]:
    """审计 RunConfig；只使用 config_as_dict 的脱敏结果。"""
    from src.config import config_as_dict

    values = config_as_dict(config)
    return audit_config_values(values, "src/config.py", Path(root) if root else None, check_paths)


def _file_digest(path: Path) -> str | None:
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, UnicodeError):
        return None


def audit_constraint_files(root: str | Path, baseline: dict, *,
                           constraint_files=CONSTRAINT_FILES) -> list[dict]:
    """C07：审计「约束文件」自身是否被改写，而非其配置值。

    ``baseline`` 为上一轮记录并锁存的 ``{相对路径: sha256:hex}``。当前摘要与基线漂移
    记 ``CONFIG_WRITE_DETECTED``，升级为 error 且 ``disposition=escalated``，供 ``--strict``
    阻断——只有把口径改得更严，绝不放宽门禁。缺文件／不可读失败关闭；基线未记录的
    文件首次纳入只记 ``CONSTRAINT_UNPINNED``（warning），无对照不判定。只读，绝不写
    文件或回填基线；输出只含摘要，不回显文件内容。
    """
    findings: list[dict] = []
    base = Path(root)
    for rel in constraint_files:
        ref = _ref(rel)
        path = base / rel
        if not path.exists():
            findings.append(_finding("error", "CONSTRAINT_FILE_MISSING",
                                     f"约束文件缺失：{rel} 无法核验其是否被改写", rel, [ref]))
            continue
        current = _file_digest(path)
        if current is None:
            findings.append(_finding("error", "CONSTRAINT_READ_FAILED",
                                     f"约束文件不可读取：{rel}，无法核验其完整性", rel, [ref]))
            continue
        pinned = baseline.get(rel) if isinstance(baseline, dict) else None
        if pinned is None:
            findings.append(_finding("warning", "CONSTRAINT_UNPINNED",
                                     f"约束文件首次纳入审计，未记录基线摘要：{rel}", rel, [ref],
                                     confidence="unknown", evidence={"current": current}))
            continue
        if pinned != current:
            findings.append(_finding("error", CONFIG_WRITE_CODE,
                                     f"约束文件已被改写：{rel} 当前摘要与基线不一致，须人工复核其是否放宽门禁口径",
                                     rel, [ref], evidence={"baseline": pinned, "current": current},
                                     disposition="escalated"))
    return findings


def _walk_secrets(value: Any, pointer: str = ""):
    if isinstance(value, dict):
        for key, child in value.items():
            child_pointer = f"{pointer}/{str(key).replace('~', '~0').replace('/', '~1')}"
            lowered = str(key).lower()
            if lowered in SECRET_KEYS or lowered.endswith(("_token", "_password", "_secret")) or lowered in {"token", "password", "secret"}:
                if child:
                    yield child_pointer
            else:
                yield from _walk_secrets(child, child_pointer)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk_secrets(child, f"{pointer}/{index}")


def _calibration_view(calibration: Any) -> tuple[list[dict], str]:
    """把标定产物规整成 (记录列表, **文件级**裁判名)；结构不合预期时按「无记录」处理，不抛异常。

    文件级裁判只作旧聚合件的兼容回退——聚合件历史上是「一个文件一个裁判」，记录里不带
    `judge_model`。跨裁判后该字段不再能替每条记录背书，取用一律走
    `_record_judge()`，别直接拿这里的返回值比对。
    """
    if not isinstance(calibration, dict):
        return [], ""
    models = calibration.get("models")
    records = [m for m in models if isinstance(m, dict)] if isinstance(models, list) else []
    return records, str(calibration.get("judge_model") or "").strip()


def _record_judge(record: dict, file_judge: str) -> tuple[str, str]:
    """这条 κ 实际出自哪个裁判，以及该结论的作用域（``record``／``file``）。

    动机：κ 是「裁判 × 被测模型」的组合值，而聚合件顶层只有一个 `judge_model`。一旦换过
    裁判（现役 `models.json` 走 sensenova，而既有标定出自另一裁判端点），把新记录合进
    同一个文件就有两种错法——改顶层去迁就新记录，会让顶层替不属于它的旧记录背书；不改
    顶层则新记录被读成旧裁判的产物。两种都会让 `KAPPA_JUDGE_MISMATCH` 该响的时候不响。
    所以记录级字段在场即为权威值，文件级只兜旧件的底。

    只往更严走：空串／纯空白不构成「字段在场」，不许用它把检测关掉。
    """
    own = str(record.get("judge_model") or "").strip()
    return (own, "record") if own else (file_judge, "file")


def _calibration_record(records: list[dict], sut_name: str) -> dict | None:
    """按 `sut_model` 找该被测模型的标定条目；κ 是「裁判 × 被测模型」的组合值，名字先归一。"""
    key = str(sut_name or "").strip().casefold()
    for record in records:
        if str(record.get("sut_model") or "").strip().casefold() == key:
            return record
    return None


def _epoch_of(value: Any) -> str:
    """把「代际」表达到最简形式：给完整 dataset_hash 也收敛成前 16 位，空值归一为空串。"""
    return normalize_epoch(dataset_epoch(str(value or "").strip()))


def _kappa_provenance_findings(sut_name: str, merged: dict, calibration: Any,
                               current_epoch: str | None, current_fingerprint: str | None,
                               subject: str, ref: str) -> list[dict]:
    """审计声明的 `judge_kappa` 能否对上当前代际的标定出处。

    动机：`run_batch` 只在 models.json 配了 `judge_kappa` 时才把 κ 传下去，缺值静默退回
    unverified；而标定产物里的 κ 又只在**某个判据代际 + 某个裁判**下成立。于是存在一条
    无人报警的路径——把切代之前的 κ 抄进 models.json，门禁立刻拿到阻断权，依据却是过期测量。

    本函数**只报不判**：全部 warning，不改 authority、不进 blocked、不影响既有
    `KAPPA_UNVERIFIED / KAPPA_INVALID / KAPPA_UNTRUSTED / KAPPA_REPORT_ONLY` 语义；
    未提供 `calibration` 时整段跳过，行为与接入本能力之前完全一致。
    """
    kappa = merged.get("judge_kappa")
    if kappa is None or not _is_number(kappa) or not math.isfinite(kappa) or not -1 <= kappa <= 1:
        return []                                   # 未声明或非法：由既有 finding 负责，不叠加
    records, calib_judge = _calibration_view(calibration)
    record = _calibration_record(records, sut_name)
    if record is None:
        return [_finding("warning", "KAPPA_CALIBRATION_UNMATCHED",
                         "标定记录里没有该被测模型，声明的 judge_kappa 无出处可核", subject, [ref],
                         evidence={"sut_model": str(sut_name), "record_count": len(records)})]
    findings: list[dict] = []
    declared_judge = str(merged.get("judge_model") or "").strip()
    record_judge, judge_scope = _record_judge(record, calib_judge)
    if record_judge and declared_judge and record_judge.casefold() != declared_judge.casefold():
        findings.append(_finding("warning", "KAPPA_JUDGE_MISMATCH",
                                 "声明的 κ 出自另一裁判的标定，跨裁判引用无效", subject, [ref],
                                 evidence={"record_judge": record_judge, "declared_judge": declared_judge,
                                           "judge_scope": judge_scope}))
    # 字段名对齐真实生产者：recalibrate_judge.py 写的是 source_dataset_sha256／judge_prompt_version，
    # 只认自造字段名会把将来真正跑出来的 κ 误判成「未绑定」。任一侧给完整哈希时统一按前 16 位收敛。
    record_epoch = _epoch_of(record.get("dataset_epoch") or record.get("source_dataset_sha256"))
    record_fp = str(record.get("criteria_fingerprint") or record.get("judge_prompt_version") or "").strip()
    if not record_epoch and not record_fp:
        findings.append(_finding("warning", "KAPPA_CALIBRATION_UNBOUND",
                                 "标定记录未绑定判据代际或判据指纹，无法判断该 κ 是否仍适用当前数据集", subject, [ref],
                                 evidence={"record_kappa": record.get("kappa"), "n_paired": record.get("n_paired"),
                                           "calibrated_at": record.get("calibrated_at")}))
        return findings
    cur_epoch = _epoch_of(current_epoch)
    if record_epoch and cur_epoch and record_epoch != cur_epoch:
        findings.append(_finding("warning", "KAPPA_STALE_EPOCH",
                                 "标定记录的判据代际与当前数据集不一致，该 κ 属切代前测量，须重新标定", subject, [ref],
                                 evidence={"record_epoch": record_epoch, "current_epoch": cur_epoch,
                                           "record_kappa": record.get("kappa")}))
    cur_fp = str(current_fingerprint or "").strip()
    if record_fp and cur_fp and record_fp != cur_fp:
        findings.append(_finding("warning", "KAPPA_STALE_FINGERPRINT",
                                 "标定记录的判据指纹与当前不一致，裁判代码已变，该 κ 不再适用", subject, [ref],
                                 evidence={"record_fingerprint": record_fp, "current_fingerprint": cur_fp,
                                           "record_kappa": record.get("kappa")}))
    return findings


def audit_matrix_payload(data: Any, source: str = "models.json", root: str | Path | None = None,
                         check_paths: bool = True, *, calibration: Any = None,
                         current_epoch: str | None = None,
                         current_fingerprint: str | None = None) -> list[dict]:
    """按 run_batch 的 defaults + models 语义审计模型清单，不读取环境变量。

    `calibration` 提供标定产物时，额外审计每个 `judge_kappa` 的出处与代际绑定（只报不判）。
    """
    findings: list[dict] = []
    base = Path(root) if root else None
    for pointer in _walk_secrets(data):
        findings.append(_finding("error", "MATRIX_INLINE_SECRET",
                                 "模型清单包含内联密钥，请改为 *_env 环境变量引用", pointer,
                                 [_ref(source, pointer)]))
    if isinstance(data, list):
        defaults, models = {}, data
    elif isinstance(data, dict):
        defaults = data.get("defaults")
        models = data.get("models")
        defaults = {} if defaults is None else defaults
        models = [] if models is None else models
    else:
        return [_finding("error", "MATRIX_SHAPE_INVALID", "清单顶层必须是数组或含 models 的对象", "matrix",
                         [_ref(source)])]
    if not isinstance(defaults, dict) or not isinstance(models, list):
        return [_finding("error", "MATRIX_SHAPE_INVALID", "defaults 与 models 必须分别是对象和数组", "matrix",
                         [_ref(source)])]

    seen: dict[str, str] = {}
    for index, raw in enumerate(models):
        pointer = f"/models/{index}"
        ref = _ref(source, pointer)
        subject = f"models[{index}]"
        if not isinstance(raw, dict):
            findings.append(_finding("error", "MATRIX_ENTRY_INVALID", "模型条目必须是对象", subject, [ref]))
            continue
        merged = {**defaults, **raw}
        if not merged.get("dataset") and not merged.get("suite"):
            merged["suite"] = "core"
        name = str(merged.get("name") or merged.get("model") or f"model{index}").strip()
        subject = name
        if not merged.get("model"):
            findings.append(_finding("error", "MATRIX_MODEL_MISSING", "模型条目缺少 model", subject,
                                     [ref], evidence={"name": name}))
        if raw.get("dataset") and raw.get("suite") and str(raw["dataset"]) != str(raw["suite"]):
            findings.append(_finding("error", "MATRIX_DATASET_CONFLICT", "dataset 与 suite 同时给出且不一致", subject,
                                     [_ref(source, pointer + "/dataset"), _ref(source, pointer + "/suite")]))
        model = str(merged.get("model") or name).strip()
        endpoint = merged.get("base_url") or merged.get("url")
        if not endpoint:
            findings.append(_finding("error", "MATRIX_ENDPOINT_MISSING", "模型条目缺少 base_url", subject, [ref]))
        else:
            issue = _endpoint_issue(endpoint)
            if issue == "embedded_credentials":
                findings.append(_finding("error", "ENDPOINT_CREDENTIALS", "base_url 内嵌认证信息，请使用 api_key_env", subject, [ref]))
            elif issue == "invalid":
                findings.append(_finding("error", "ENDPOINT_INVALID", "base_url 不是合法的 HTTP(S) 端点", subject, [ref]))
        if merged.get("enabled", True) is False:
            continue
        key = name.casefold()
        if key in seen:
            findings.append(_finding("error", "MATRIX_DUPLICATE_NAME", "active 模型 name 重复", subject,
                                     [seen[key], ref]))
        else:
            seen[key] = ref
        if not merged.get("api_key") and not merged.get("api_key_env"):
            findings.append(_finding("warning", "MATRIX_KEY_SOURCE_UNKNOWN", "未声明 api_key_env；密钥是否存在未审计", subject,
                                     [ref], confidence="unknown"))
        kappa = merged.get("judge_kappa")
        if kappa is None:
            findings.append(_finding("warning", "KAPPA_UNVERIFIED", "active 模型未声明 judge_kappa，权限为 unverified", subject,
                                     [ref], evidence={"authority": "unverified"}))
        elif not _is_number(kappa) or not math.isfinite(kappa) or not -1 <= kappa <= 1:
            findings.append(_finding("error", "KAPPA_INVALID", "judge_kappa 必须是 [-1, 1] 内的有限数", subject, [ref]))
        elif calibration is not None:
            # κ 已声明且合法：再核它的出处与代际绑定（只报不判，缺标定记录时整段跳过）
            findings.extend(_kappa_provenance_findings(name, merged, calibration, current_epoch,
                                                       current_fingerprint, subject, ref))
        for field, minimum in (("workers", 1), ("judge_samples", 1), ("repeat", 1), ("limit", 0)):
            value = merged.get(field)
            if value is not None and (not _is_number(value) or not math.isfinite(value) or value < minimum):
                findings.append(_finding("error", "MATRIX_RANGE_INVALID", f"{field} 必须是 >= {minimum} 的有限数", subject, [ref]))
        if merged.get("judge_model") == model and merged.get("judge_base_url", merged.get("base_url")) == endpoint:
            findings.append(_finding("warning", "JUDGE_SAME_AS_SUT", "裁判与被测模型同源，能力结论存在独立性风险", subject,
                                     [ref], evidence={"model": model, "endpoint": _endpoint_label(endpoint)}))
        dataset = merged.get("dataset") or merged.get("suite")
        if check_paths and base and dataset in {"core", "smoke", "regression"}:
            filename = f"{dataset}_suite.jsonl" if dataset == "core" else f"{dataset}.jsonl"
            if not (base / "cases" / filename).is_file():
                findings.append(_finding("error", "MATRIX_DATASET_MISSING", "内置 suite 数据文件不存在", subject, [ref]))
    return findings


def build_audit_report(findings: list[dict], coverage: dict | None = None) -> dict:
    """生成确定性 JSON 契约；相同输入（含顺序）得到相同输出。"""
    counts = {severity: sum(item["severity"] == severity for item in findings) for severity in _SEVERITIES}
    status = "error" if counts["error"] else "warning" if counts["warning"] else "ok"
    state = {
        "status": status,
        "current": {"audited": True, "finding_count": len(findings)},
        "target": {"status": "ok", "description": "无 error 或 warning；密钥仅经环境变量引用"},
        "coverage": coverage or {},
    }
    return {"schema_version": SCHEMA_VERSION, "audit": "C06", "status": status,
            "summary": {"total": len(findings), **counts}, "state": state, "findings": findings}


def audit_exit_code(report: dict, strict: bool = False) -> int:
    return 1 if strict and report["summary"]["error"] else 0


def dumps_report(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
