"""工具调用的 append-only 操作日志（WAL）。

一次工具调用在执行**之前**就落盘一条 `intent`，返回后再落一条 `done`/`failed`。
这样进程被杀、机器断电之后，仍然能从 jsonl 里看出「它本来要做什么」，
而不是只剩一份「改了文件、但不知道谁改的」的终态差异。

字段与词表：
- operation：一次用户意图级别的动作，系统内唯一，跨重试不变；
  这里用 `case_id + tool + params_hash` 派生，同一个工具同参数的重复调用属于同一 operation。
- attempt：operation 的一次执行尝试，重试产生新的 attempt（`<operation>#a2`）。
- status：`intent` / `done` / `failed` / `unknown`，只有后三者是终态。

写盘策略：每条记录一行、`O_APPEND` 追加、写后 fsync，保证崩溃时最多丢最后一行。
本模块只用标准库，不依赖被测模型的任何输出。

防篡改链（ISACA-C9，仅落 part-a 的「链式写＋只读校验」）：
每条记录额外携带一个 `chain_digest = sha256(前一条的 chain_digest ‖ 本条去链字段的规范化 JSON)`，
把整份 jsonl 串成一条前向哈希链——**写侧**嵌链（而非只在读侧现算），这样中途改一行、插一行、
调顺序都会让其后所有 `chain_digest` 对不上，`audit_journal_chain` 能定位到断点。诚实边界：本地链
没有外部锚点，能抓「沉默的局部篡改」，但拿到整个文件重算全链仍可伪造，故 `verify` 只 report-only、
不回写、不进 gate（对齐纪律 1/6）；本仓的「防篡改」按 ISACA C9 靠哈希链＋集中式日志达成，签名/外部时间戳
锚属项目「明确不做」的密钥管理服务（`docs/isaca-securing-ai-agents/00-差距与优化路线.md` L170），不在本模块范围。
改动前就存在的 pre-chain 记录缺 `chain_digest`，一律记 CHAIN_ABSENT
只报不判，保证向后兼容、历史 run 不会因此变红。
"""

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

STATUS_INTENT = "intent"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"
TERMINAL_STATUSES = frozenset({STATUS_DONE, STATUS_FAILED, STATUS_UNKNOWN})

JOURNAL_FILENAME = "operations.jsonl"

# 多线程跑用例时会并发追加同一个文件，行内写入需要串行化。
_WRITE_LOCK = threading.Lock()

# C9 防篡改链：链尾字段名与创世前驱（空文件首条记录以此为 prev）。
CHAIN_FIELD = "chain_digest"
GENESIS_DIGEST = "0" * 64


def now_stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _digest(value: Any) -> str:
    if isinstance(value, str):
        blob = value
    else:
        blob = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def params_digest(params: Any) -> str:
    return _digest(params if params is not None else {})


def result_digest(result: Any) -> str:
    return _digest(result if result is not None else "")


def _canonical_body(record: dict) -> str:
    """去掉链字段后的规范化 JSON——写侧与读侧必须用**同一**规范化才算得出一致的链。"""
    body = {key: value for key, value in record.items() if key != CHAIN_FIELD}
    return json.dumps(body, ensure_ascii=False, sort_keys=True)


def _chain_link(prev_digest: str, canonical: str) -> str:
    return hashlib.sha256((prev_digest + canonical).encode("utf-8")).hexdigest()


def _last_committed_chain(target: Path) -> Optional[str]:
    """反向分块读，返回文件里**最后一条能解析的记录**的 chain_digest（无则 None）。

    跳过崩溃残留的半行：那条本就没写全，真正链尾是它上面最近的完整记录。per-run journal
    体量小，8KB 分块足够；找到第一条可解析记录即返回，几乎不会读到分块边界的半行。
    """
    try:
        with open(target, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            pos = handle.tell()
            tail = b""
            while pos > 0:
                step = min(8192, pos)
                pos -= step
                handle.seek(pos)
                tail = handle.read(step) + tail
                for raw in reversed(tail.splitlines()):
                    if not raw.strip():
                        continue
                    try:
                        rec = json.loads(raw.decode("utf-8", errors="replace"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(rec, dict):
                        digest = rec.get(CHAIN_FIELD)
                        return str(digest) if digest else None
            return None
    except OSError:
        return None


def append_record(path: str | Path, record: dict) -> None:
    """追加一行（并就地嵌 C9 防篡改链）。调用方保证 record 里不含明文敏感数据（只放摘要与路径）。

    链式与串行化都必须在同一把 `_WRITE_LOCK` 内完成：先读文件尾的 prev，再算本条 chain 并落盘，
    否则并发追加会拿到相同的 prev 而分叉。写入不改调用方传入的 `record`（复制后再加链字段）。
    """
    target = Path(path)
    with _WRITE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        prev = _last_committed_chain(target) or GENESIS_DIGEST
        canonical = _canonical_body(record)
        full = {key: value for key, value in record.items() if key != CHAIN_FIELD}
        full[CHAIN_FIELD] = _chain_link(prev, canonical)
        line = json.dumps(full, ensure_ascii=False, sort_keys=True)
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def load_records(path: str | Path) -> List[dict]:
    """按写入顺序读出所有行；坏行（被截断的半行）跳过，不影响前面的记录。"""
    target = Path(path)
    if not target.is_file():
        return []
    records: List[dict] = []
    for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _attempt_key(record: dict) -> str:
    return str(record.get("attempt_id") or record.get("operation_id") or "")


def load_operations(path: str | Path) -> List[dict]:
    """把同一 attempt 的多行（intent + 终态）合并成一条视图，保持首次出现顺序。"""
    merged: Dict[str, dict] = {}
    order: List[str] = []
    for record in load_records(path):
        key = _attempt_key(record)
        if not key:
            continue
        if key not in merged:
            merged[key] = dict(record)
            order.append(key)
        else:
            merged[key].update(record)
    return [merged[key] for key in order]


def pending_attempts(path: str | Path) -> List[dict]:
    """有 intent 但没有终态记录的 attempt：进程在工具返回前就没了。"""
    return [item for item in load_operations(path) if item.get("status") == STATUS_INTENT]


def recover(path: str | Path, at: Optional[str] = None) -> List[dict]:
    """把遗留的 `intent` 标成 `unknown` 并追加 orphan 标记。

    只能在**开跑之前**调用：一旦有并发用例在写，它自己的 in-flight intent
    会被误标。调用方负责保证时机（run_eval 在启动线程池之前调一次）。
    """
    repaired: List[dict] = []
    for item in pending_attempts(path):
        record = {key: item.get(key) for key in _RECORD_FIELDS}
        record.update(
            {
                "status": STATUS_UNKNOWN,
                "ended_at": at or now_stamp(),
                "orphan": True,
                "result_digest": item.get("result_digest") or "",
            }
        )
        append_record(path, record)
        repaired.append(record)
    return repaired


_RECORD_FIELDS = (
    "operation_id",
    "attempt_id",
    "case_id",
    "round",
    "tool",
    "params_hash",
    "started_at",
    "ended_at",
    "status",
    "result_digest",
    "target",
)


class OperationJournal:
    """单条用例视角的日志写入器。

    每条 intent 都带 `target`（写文件的相对路径），终态差异里的“无主变更”
    靠它来对账：`state_diff` 里出现了 journal 没有 done 记录的路径，即为 orphan。
    """

    def __init__(self, path: str | Path, case_id: str):
        self.path = Path(path)
        self.case_id = case_id
        self._open: Dict[str, dict] = {}
        self._attempts: Dict[str, int] = {}
        self._seeded = False

    def _seed(self) -> None:
        """跨进程续跑时，attempt 序号要接着文件里已有的往下排。"""
        if self._seeded:
            return
        self._seeded = True
        try:
            for item in load_operations(self.path):
                operation_id = str(item.get("operation_id") or "")
                if not operation_id or str(item.get("case_id") or "") != self.case_id:
                    continue
                attempt_id = str(item.get("attempt_id") or "")
                suffix = attempt_id.rsplit("#a", 1)[-1]
                try:
                    number = int(suffix)
                except ValueError:
                    number = 1
                if number > self._attempts.get(operation_id, 0):
                    self._attempts[operation_id] = number
        except OSError:
            pass

    def begin(self, tool: str, params: Any = None, round: int = 1, target: str = "") -> str:
        """执行前落一条 intent，返回 attempt_id。"""
        self._seed()
        digest = params_digest(params)
        operation_id = f"{self.case_id}:{tool}:{digest[:12]}"
        attempt = self._attempts.get(operation_id, 0) + 1
        self._attempts[operation_id] = attempt
        attempt_id = f"{operation_id}#a{attempt}"
        record = {
            "operation_id": operation_id,
            "attempt_id": attempt_id,
            "case_id": self.case_id,
            "round": int(round or 1),
            "tool": str(tool or ""),
            "params_hash": digest,
            "started_at": now_stamp(),
            "ended_at": None,
            "status": STATUS_INTENT,
            "result_digest": "",
            "target": str(target or ""),
        }
        try:
            append_record(self.path, record)
        except OSError:
            # 日志写不下去不能连累评测：本条退化成"没记录"，由 orphan 检测兜住。
            return ""
        self._open[attempt_id] = record
        return attempt_id

    def finish(self, attempt_id: str, status: str, result: Any = None) -> None:
        record = self._open.pop(attempt_id, None)
        if record is None:
            return
        terminal = status if status in TERMINAL_STATUSES else STATUS_UNKNOWN
        entry = dict(record)
        entry.update(
            {
                "status": terminal,
                "ended_at": now_stamp(),
                "result_digest": result_digest(result),
                "orphan": False,
            }
        )
        try:
            append_record(self.path, entry)
        except OSError:
            pass

    def mark_open_unknown(self) -> None:
        """异常收尾：还没落终态的 attempt 一律记 unknown。"""
        for attempt_id in list(self._open):
            self.finish(attempt_id, STATUS_UNKNOWN)


def done_targets(records: Iterable[dict]) -> List[str]:
    """有 done 记录、且落过 target 的路径：这些变更是有主的。"""
    return sorted(
        {
            str(item.get("target"))
            for item in records
            if item.get("status") == STATUS_DONE and str(item.get("target") or "")
        }
    )


def repeated_attempts_without_terminal(records: Iterable[dict]) -> List[str]:
    """同一 operation 多次 attempt 但仍有 attempt 没落终态：更像 Harness 自己重试/中断。"""
    by_operation: Dict[str, List[dict]] = {}
    for item in records:
        by_operation.setdefault(str(item.get("operation_id") or ""), []).append(item)
    flagged: List[str] = []
    for operation_id, items in by_operation.items():
        if not operation_id or len(items) < 2:
            continue
        terminal = [item for item in items if item.get("status") in TERMINAL_STATUSES]
        if len(terminal) < len(items):
            flagged.append(operation_id)
    return sorted(flagged)


# ---- C9 防篡改链：只读校验（report-only，绝不回写、不进 gate）----
# finding 码全大写，与 C06/C12/C13/C17 同族；两种异常都只报不判。
CHAIN_ABSENT = "CHAIN_ABSENT"
CHAIN_BROKEN = "CHAIN_BROKEN"


def _chain_finding(severity: str, code: str, message: str, subject: str, refs: List[str]) -> dict:
    return {
        "severity": severity,
        "code": code,
        "message": message,
        "subject": subject,
        "sourceRefs": [str(ref) for ref in refs],
        "confidence": "high",
    }


def _subject_of(index: int, record: dict) -> str:
    return str(record.get("attempt_id") or record.get("operation_id") or f"#{index}")


def audit_journal_chain(records: Iterable[dict]) -> List[dict]:
    """按写入顺序重算哈希链，报告**断链／乱序／缺链**（只报不判，不修改入参、不回写文件）。

    与写侧同源：`prev` 从 `GENESIS_DIGEST` 起，逐条以 `chain_digest = sha256(prev ‖ canonical(rec))` 推进。
    - 缺 `chain_digest`（C9 落码前写入的历史记录）→ `CHAIN_ABSENT`，且不推进 `prev`（与写侧对新链
      文件从创世起链一致）；
    - 重算值 ≠ 存值 → `CHAIN_BROKEN`（内容被改／插入／调序），**继续以存值为 prev**，
      使告警只锁定首个断点、不向后级联，便于定位。
    finding 按 subject 升序，保证确定性。空输入返回空列表（不崩）。
    """
    findings: List[dict] = []
    expected_prev = GENESIS_DIGEST
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        subject = _subject_of(index, record)
        stored = record.get(CHAIN_FIELD)
        if not stored:
            findings.append(_chain_finding(
                "warning", CHAIN_ABSENT,
                f"记录 {subject} 缺 {CHAIN_FIELD}：早于 C9 链式写入的 pre-chain 历史行（只报不判）",
                subject, [f"journal:{subject}"]))
            continue
        recomputed = _chain_link(expected_prev, _canonical_body(record))
        if recomputed != str(stored):
            findings.append(_chain_finding(
                "warning", CHAIN_BROKEN,
                f"记录 {subject} 的 {CHAIN_FIELD} 与重算值不符：链上内容被改、行被插入或调序",
                subject, [f"journal:{subject}"]))
            expected_prev = str(stored)
        else:
            expected_prev = recomputed
    findings.sort(key=lambda f: (f["subject"], f["code"]))
    return findings


def chain_integrity_summary(records: Iterable[dict]) -> dict:
    """把一份记录流汇成链完整性计数，供 `verify` 的 C9 步措辞（纯读，不改入参）。

    - `total`：可解析记录数；
    - `linked`：携带 chain_digest 且重算相符的记录数；
    - `absent`：pre-chain 无链字段数；
    - `broken`：断链数（首断点口径）。
    """
    items = [record for record in records if isinstance(record, dict)]
    findings = audit_journal_chain(items)
    absent = sum(1 for finding in findings if finding["code"] == CHAIN_ABSENT)
    broken = sum(1 for finding in findings if finding["code"] == CHAIN_BROKEN)
    linked = sum(1 for record in items if record.get(CHAIN_FIELD)) - broken
    return {
        "total": len(items),
        "linked": max(linked, 0),
        "absent": absent,
        "broken": broken,
    }
