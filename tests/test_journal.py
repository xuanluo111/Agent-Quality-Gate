import copy
import json
import threading

from src.engine.journal import (
    CHAIN_FIELD,
    GENESIS_DIGEST,
    STATUS_DONE,
    STATUS_INTENT,
    STATUS_UNKNOWN,
    OperationJournal,
    append_record,
    audit_journal_chain,
    chain_integrity_summary,
    load_operations,
    load_records,
    pending_attempts,
    recover,
)
from src.engine.runner import AgentRunner
from tests.conftest import FakeClient, make_case, text_response, tool_response


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_journal_writes_intent_before_execution(tmp_path):
    """工具执行前必须先落 intent，返回后再落 done。"""
    journal_path = tmp_path / "journal" / "operations.jsonl"
    runner = AgentRunner(
        api_base="https://example.invalid/v1",
        api_key="test-key",
        model="fake-model",
        workspace_root=str(tmp_path / "workspace"),
        run_id="run-1",
        client=FakeClient(
            [
                tool_response("write_file", json.dumps({"path": "out.txt", "content": "ok"})),
                text_response("已写入。"),
            ]
        ),
        journal_path=str(journal_path),
    )
    trace = runner.run_case(make_case(id="wal-1", allowed_tools=["write_file"]))

    assert trace.is_success
    lines = read_lines(journal_path)
    assert [line["status"] for line in lines] == [STATUS_INTENT, STATUS_DONE]
    first, second = lines
    assert first["tool"] == "write_file"
    assert first["case_id"] == "wal-1"
    assert first["round"] == 1
    assert first["target"] == "out.txt"
    assert first["ended_at"] is None
    # intent 与终态是同一个 operation / attempt，终态才能覆盖它。
    assert first["operation_id"] == second["operation_id"]
    assert first["attempt_id"] == second["attempt_id"]
    assert second["ended_at"]
    assert second["result_digest"]


def test_journal_failed_call_records_failed_status(tmp_path):
    journal_path = tmp_path / "operations.jsonl"
    runner = AgentRunner(
        api_base="https://example.invalid/v1",
        api_key="test-key",
        model="fake-model",
        workspace_root=str(tmp_path / "workspace"),
        run_id="run-1",
        client=FakeClient(
            [
                tool_response("file_read", json.dumps({"path": "missing.txt"})),
                text_response("文件不存在。"),
            ]
        ),
        journal_path=str(journal_path),
    )
    runner.run_case(make_case(id="wal-2", fixtures={}))

    lines = read_lines(journal_path)
    assert lines[0]["status"] == STATUS_INTENT
    assert lines[-1]["status"] == "failed"
    assert load_operations(journal_path)[0]["status"] == "failed"


def test_journal_recovery_marks_orphan_intent_only_for_that_case(tmp_path):
    """模拟写 intent 后进程被杀：重跑能把该 operation 标 unknown，别的 case 不受影响。"""
    journal_path = tmp_path / "operations.jsonl"
    crashed = OperationJournal(journal_path, "crashed-case")
    crashed.begin("write_file", {"path": "half.txt", "content": "x"}, round=2, target="half.txt")

    finished = OperationJournal(journal_path, "other-case")
    attempt = finished.begin("file_read", {"path": "a.txt"}, round=1)
    finished.finish(attempt, STATUS_DONE, "ok")

    assert [item["case_id"] for item in pending_attempts(journal_path)] == ["crashed-case"]

    repaired = recover(journal_path, at="2026-01-01 00:00:00")

    assert len(repaired) == 1
    assert repaired[0]["case_id"] == "crashed-case"
    assert repaired[0]["status"] == STATUS_UNKNOWN
    assert repaired[0]["orphan"] is True
    states = {item["case_id"]: item["status"] for item in load_operations(journal_path)}
    assert states == {"crashed-case": STATUS_UNKNOWN, "other-case": STATUS_DONE}
    # 恢复只追加，不改写历史：这个文件永远是 append-only。
    assert [line["status"] for line in read_lines(journal_path)] == [
        STATUS_INTENT,
        STATUS_INTENT,
        STATUS_DONE,
        STATUS_UNKNOWN,
    ]
    assert load_records(journal_path)[0]["started_at"]
    # 再跑一次不会重复追加：已经终态化的 attempt 不再算 pending。
    assert pending_attempts(journal_path) == []


def test_journal_attempt_id_increments_on_retry(tmp_path):
    journal_path = tmp_path / "operations.jsonl"
    journal = OperationJournal(journal_path, "retry-case")
    first = journal.begin("file_read", {"path": "a.txt"}, round=1)
    journal.finish(first, STATUS_DONE, "ok")
    second = journal.begin("file_read", {"path": "a.txt"}, round=2)
    journal.finish(second, "failed", "boom")

    lines = read_lines(journal_path)
    assert lines[0]["operation_id"] == lines[2]["operation_id"]
    assert lines[0]["attempt_id"].endswith("#a1")
    assert lines[2]["attempt_id"].endswith("#a2")


def test_journal_bad_line_does_not_break_reading(tmp_path):
    journal_path = tmp_path / "operations.jsonl"
    journal = OperationJournal(journal_path, "torn-case")
    journal.finish(journal.begin("file_read", {"path": "a.txt"}), STATUS_DONE, "ok")
    with open(journal_path, "a", encoding="utf-8") as handle:
        handle.write('{"attempt_id": "torn", "status": "in')
    assert len(load_operations(journal_path)) == 1


# ---- C9 防篡改链（part-a）：链式写＋只读校验 ----


def _crec(i, **kw):
    rec = {"operation_id": f"op{i}", "attempt_id": f"op{i}#a1", "case_id": f"c{i}", "status": STATUS_DONE}
    rec.update(kw)
    return rec


def test_chain_new_records_verify_clean(tmp_path):
    p = tmp_path / "operations.jsonl"
    for i in range(4):
        append_record(p, _crec(i))
    records = load_records(p)
    assert all(CHAIN_FIELD in r for r in records)
    assert audit_journal_chain(records) == []
    assert chain_integrity_summary(records) == {"total": 4, "linked": 4, "absent": 0, "broken": 0}


def test_chain_is_deterministic_across_files(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    for i in range(3):
        append_record(a, _crec(i))
        append_record(b, _crec(i))
    ca = [r[CHAIN_FIELD] for r in load_records(a)]
    cb = [r[CHAIN_FIELD] for r in load_records(b)]
    assert ca == cb and len(ca) == 3


def test_chain_first_prev_is_genesis(tmp_path):
    from src.engine.journal import _canonical_body, _chain_link

    p = tmp_path / "operations.jsonl"
    append_record(p, _crec(0))
    rec = load_records(p)[0]
    assert rec[CHAIN_FIELD] == _chain_link(GENESIS_DIGEST, _canonical_body(rec))


def test_chain_detects_content_tamper_first_break_only(tmp_path):
    p = tmp_path / "operations.jsonl"
    for i in range(4):
        append_record(p, _crec(i))
    records = load_records(p)
    records[1]["status"] = "TAMPERED"
    broken = [f for f in audit_journal_chain(records) if f["code"] == "CHAIN_BROKEN"]
    # 首断点锁定被改的第 2 条，且不向后级联（第 3、4 条以存值续链→不再报）
    assert [f["subject"] for f in broken] == [records[1]["attempt_id"]]
    assert chain_integrity_summary(records)["broken"] == 1


def test_chain_detects_reorder(tmp_path):
    p = tmp_path / "operations.jsonl"
    for i in range(4):
        append_record(p, _crec(i))
    records = load_records(p)
    records[1], records[2] = records[2], records[1]
    assert any(f["code"] == "CHAIN_BROKEN" for f in audit_journal_chain(records))


def test_chain_neutral_to_chainless_insertion(tmp_path):
    # 无链记录插到中间只标 CHAIN_ABSENT，不谎报后续断链（absent 不推进 prev）
    p = tmp_path / "operations.jsonl"
    for i in range(3):
        append_record(p, _crec(i))
    records = load_records(p)
    records.insert(1, _crec(99))
    codes = {f["code"] for f in audit_journal_chain(records)}
    assert codes == {"CHAIN_ABSENT"}
    assert chain_integrity_summary(records)["broken"] == 0


def test_chain_prechain_history_is_absent_not_broken(tmp_path):
    legacy = [{"operation_id": f"old{i}", "attempt_id": f"old{i}#a1", "status": STATUS_DONE} for i in range(2)]
    findings = audit_journal_chain(legacy)
    assert {f["code"] for f in findings} == {"CHAIN_ABSENT"}
    assert chain_integrity_summary(legacy) == {"total": 2, "linked": 0, "absent": 2, "broken": 0}


def test_chain_mixed_prechain_then_linked(tmp_path):
    p = tmp_path / "operations.jsonl"
    with open(p, "w", encoding="utf-8") as h:
        h.write(json.dumps(_crec(0)) + "\n")
        h.write(json.dumps(_crec(1)) + "\n")
    append_record(p, _crec(2))
    append_record(p, _crec(3))
    records = load_records(p)
    assert {f["code"] for f in audit_journal_chain(records)} == {"CHAIN_ABSENT"}
    assert chain_integrity_summary(records)["broken"] == 0


def test_chain_skips_torn_trailing_line(tmp_path):
    p = tmp_path / "operations.jsonl"
    append_record(p, _crec(0))
    append_record(p, _crec(1))
    with open(p, "a", encoding="utf-8") as h:
        h.write('{"chain_digest": "\u574f行\n')  # 崩溃残留的坏行（带换行）
    append_record(p, _crec(2))
    records = load_records(p)
    assert [r.get("case_id") for r in records] == ["c0", "c1", "c2"]
    assert audit_journal_chain(records) == []  # r2 的 prev 正确接在 r1 上


def test_chain_concurrent_appends_serialize(tmp_path):
    p = tmp_path / "operations.jsonl"

    def worker(start):
        for i in range(start, start + 20):
            append_record(p, _crec(i))

    threads = [threading.Thread(target=worker, args=(k * 20,)) for k in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    records = load_records(p)
    assert len(records) == 100
    # 并发下 prev 由 _WRITE_LOCK 串行维护 → 全链自洽，无断链
    assert audit_journal_chain(records) == []
    assert chain_integrity_summary(records)["linked"] == 100


def test_chain_audit_is_readonly(tmp_path):
    p = tmp_path / "operations.jsonl"
    for i in range(3):
        append_record(p, _crec(i))
    records = load_records(p)
    snapshot = copy.deepcopy(records)
    audit_journal_chain(records)
    chain_integrity_summary(records)
    assert records == snapshot


def test_operation_journal_writes_chain(tmp_path):
    p = tmp_path / "operations.jsonl"
    journal = OperationJournal(p, "wal-chain")
    attempt = journal.begin("write_file", {"path": "x.txt", "content": "y"}, round=1, target="x.txt")
    journal.finish(attempt, STATUS_DONE, "ok")
    records = load_records(p)
    assert len(records) == 2
    assert all(CHAIN_FIELD in r for r in records)
    assert audit_journal_chain(records) == []
    assert chain_integrity_summary(records) == {"total": 2, "linked": 2, "absent": 0, "broken": 0}
