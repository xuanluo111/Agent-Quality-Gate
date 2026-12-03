"""C12 证据锚点：把代码引用钉成 ``{file, lines, commit, digest}``，供复核行号漂移。

痛点是「引用锚点随代码漂移变成假证」——裸 ``file:line`` 一旦被增删行就指向别处。
本模块只读、零模型、report-only：
- ``pin_evidence_anchor`` 记录被引用行区间的**内容摘要**（不落原文，防泄漏）与提交号；
- ``check_evidence_anchor`` 重算并给出 fresh / stale / missing / unreadable 状态；
- ``audit_evidence_anchors`` 只把有问题的锚点转成 C06 同族的 finding（缺文件/不可读
  为 error，行区间或内容漂移为 warning），绝不回填、绝不回显被引用文件内容。
它不改默认 gate、通过率、排名、κ 权限或历史产物；接入报告默认链需另配消费方。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

EVIDENCE_ANCHOR_SCHEMA = "1.0"

EVIDENCE_ANCHOR_FRESH = "EVIDENCE_ANCHOR_FRESH"
EVIDENCE_ANCHOR_STALE = "EVIDENCE_ANCHOR_STALE"
EVIDENCE_ANCHOR_MISSING = "EVIDENCE_ANCHOR_MISSING"
EVIDENCE_ANCHOR_UNREADABLE = "EVIDENCE_ANCHOR_UNREADABLE"

# check 状态 → finding 严重级别；fresh 不产条目（只报问题）。
_SEVERITY = {
    EVIDENCE_ANCHOR_STALE: "warning",
    EVIDENCE_ANCHOR_MISSING: "error",
    EVIDENCE_ANCHOR_UNREADABLE: "error",
}


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_lines(root: Any, file: str) -> list[str]:
    path = Path(root) / file
    return path.read_text(encoding="utf-8").splitlines()


def _validate_lines(start: Any, end: Any) -> tuple[int, int]:
    for value in (start, end):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("锚点行号必须是 >= 1 的整数")
    if start > end:
        raise ValueError("锚点起始行不得大于结束行")
    return start, end


def pin_evidence_anchor(root: Any, file: str, start: int, end: int | None = None, *,
                        commit: str = "", symbol: str = "") -> dict:
    """钉住 ``[start, end]``（1 基闭区间，缺省等于 start）的代码证据。

    只读地把该区间的**内容**摘要化，连同 file/lines/commit/symbol 存成锚点；被引用
    文件缺失抛 ``FileNotFoundError``，行号非法或非正、区间倒挂抛 ``ValueError``，
    区间越出文件长度抛 ``ValueError``。绝不把原文写进返回结构。
    """
    if end is None:
        end = start
    start, end = _validate_lines(start, end)
    try:
        lines = _read_lines(root, file)
    except FileNotFoundError:
        raise FileNotFoundError(f"锚点引用的文件不存在：{file}")
    if end > len(lines):
        raise ValueError(f"锚点行区间 {start}-{end} 超出文件长度 {len(lines)}：{file}")
    return {
        "schema": EVIDENCE_ANCHOR_SCHEMA,
        "file": file,
        "lines": [start, end],
        "commit": commit or None,
        "symbol": symbol or None,
        "digest": _digest("\n".join(lines[start - 1:end])),
    }


def check_evidence_anchor(root: Any, anchor: dict) -> dict:
    """复核锚点在当前（或指定 root 检出）工作区是否仍然成立。只读、不回填。"""
    file = str(anchor.get("file") or "")
    recorded = anchor.get("lines") or []
    start = recorded[0] if len(recorded) >= 2 else None
    end = recorded[1] if len(recorded) >= 2 else None
    ref = f"{file}#{start}-{end}" if start and end else file
    base = {"file": file, "lines": list(recorded), "sourceRef": ref}
    try:
        lines = _read_lines(root, file)
    except FileNotFoundError:
        return {**base, "status": "missing", "code": EVIDENCE_ANCHOR_MISSING}
    except (OSError, UnicodeError):
        return {**base, "status": "unreadable", "code": EVIDENCE_ANCHOR_UNREADABLE}
    if not isinstance(start, int) or not isinstance(end, int) or start < 1 or start > end or end > len(lines):
        # 文件被删短或区间本就非法：引用位置已不可靠，按漂移处理
        return {**base, "status": "stale", "code": EVIDENCE_ANCHOR_STALE}
    if _digest("\n".join(lines[start - 1:end])) != anchor.get("digest"):
        return {**base, "status": "stale", "code": EVIDENCE_ANCHOR_STALE}
    return {**base, "status": "fresh", "code": EVIDENCE_ANCHOR_FRESH}


def _finding(code: str, message: str, subject: str, refs: list[str]) -> dict:
    return {
        "severity": _SEVERITY.get(code, "info"),
        "code": code,
        "message": message,
        "subject": subject,
        "sourceRefs": refs,
        "confidence": "high",
    }


def audit_evidence_anchors(root: Any, anchors: list[dict]) -> list[dict]:
    """把一批锚点转成 C06 同族 findings；fresh 不产条目，保持输入顺序。"""
    findings: list[dict] = []
    for anchor in anchors:
        result = check_evidence_anchor(root, anchor)
        code = result["code"]
        if code == EVIDENCE_ANCHOR_FRESH:
            continue
        subject = result["sourceRef"]
        if code == EVIDENCE_ANCHOR_MISSING:
            message = f"锚点引用的文件不存在：{result['file']}，引用无法回查"
        elif code == EVIDENCE_ANCHOR_UNREADABLE:
            message = f"锚点引用的文件不可读取：{result['file']}，无法核验引用完整性"
        else:
            message = (f"锚点行区间或内容已漂移：{subject}，原引用可能指向别处，须人工复核后再对外引用")
        findings.append(_finding(code, message, subject, [subject]))
    return findings
