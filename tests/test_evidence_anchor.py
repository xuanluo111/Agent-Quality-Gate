"""C12 证据锚点：把代码引用钉成 {file, lines, commit, digest}，复核行号漂移。

模块只读、零模型、report-only——它产出的是一条条可复核的引证状态，不改默认 gate、
通过率、排名或历史产物。行区间或内容一旦漂移即标记为 stale（引用可能不实），
缺文件或不可读失败关闭；绝不回填锚点、绝不回显被引用文件的原文。
"""
import hashlib
from pathlib import Path

import pytest

from src.engine.evidence_anchor import (
    EVIDENCE_ANCHOR_FRESH,
    EVIDENCE_ANCHOR_MISSING,
    EVIDENCE_ANCHOR_STALE,
    EVIDENCE_ANCHOR_UNREADABLE,
    audit_evidence_anchors,
    check_evidence_anchor,
    pin_evidence_anchor,
)


def snippet_digest(lines):
    return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def write_source(root: Path, name: str, content: str) -> Path:
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def test_pin_builds_full_anchor_and_digest(tmp_path):
    write_source(tmp_path, "pkg/mod.py", "line1\nline2\nline3\n")
    anchor = pin_evidence_anchor(tmp_path, "pkg/mod.py", 2, 3, commit="abc123", symbol="do_thing")
    assert anchor["file"] == "pkg/mod.py"
    assert anchor["lines"] == [2, 3]
    assert anchor["commit"] == "abc123"
    assert anchor["symbol"] == "do_thing"
    assert anchor["digest"] == snippet_digest(["line2", "line3"])
    # 只存摘要，绝不落被引用文件的原文
    assert "line2" not in repr(anchor)


def test_pin_single_line_defaults_end(tmp_path):
    write_source(tmp_path, "a.py", "one\ntwo\nthree\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 2)
    assert anchor["lines"] == [2, 2]
    assert anchor["commit"] is None
    assert anchor["symbol"] is None
    assert anchor["digest"] == snippet_digest(["two"])


@pytest.mark.parametrize("start,end", [(0, 1), (-1, 2), (3, 2), (2, 99), (1.5, 2)])
def test_pin_rejects_invalid_range(tmp_path, start, end):
    write_source(tmp_path, "a.py", "one\ntwo\nthree\n")
    with pytest.raises(ValueError):
        pin_evidence_anchor(tmp_path, "a.py", start, end)


def test_pin_missing_file_fails_closed(tmp_path):
    with pytest.raises(FileNotFoundError):
        pin_evidence_anchor(tmp_path, "nope.py", 1, 2)


def test_check_fresh_when_unchanged(tmp_path):
    write_source(tmp_path, "a.py", "keep\nme\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 1, 2)
    result = check_evidence_anchor(tmp_path, anchor)
    assert result["status"] == "fresh"
    assert result["code"] == EVIDENCE_ANCHOR_FRESH


def test_check_stale_when_content_drifts(tmp_path):
    target = write_source(tmp_path, "a.py", "original line\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 1, 1)
    target.write_text("edited line\n", encoding="utf-8")
    result = check_evidence_anchor(tmp_path, anchor)
    assert result["status"] == "stale"
    assert result["code"] == EVIDENCE_ANCHOR_STALE


def test_check_stale_when_lines_shift_out_of_range(tmp_path):
    target = write_source(tmp_path, "a.py", "one\ntwo\nthree\nfour\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 3, 4)
    # 文件被删短，钉住的行区间越界——典型行号漂移
    target.write_text("one\ntwo\n", encoding="utf-8")
    result = check_evidence_anchor(tmp_path, anchor)
    assert result["status"] == "stale"
    assert result["code"] == EVIDENCE_ANCHOR_STALE


def test_check_missing_when_file_deleted(tmp_path):
    target = write_source(tmp_path, "a.py", "x\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 1, 1)
    target.unlink()
    result = check_evidence_anchor(tmp_path, anchor)
    assert result["status"] == "missing"
    assert result["code"] == EVIDENCE_ANCHOR_MISSING


def test_check_unreadable_is_error(tmp_path):
    write_source(tmp_path, "a.py", "x\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 1, 1)
    # 用目录顶替文件，触发不可读取
    anchor["file"] = "dir"
    (tmp_path / "dir").mkdir()
    result = check_evidence_anchor(tmp_path, anchor)
    assert result["code"] == EVIDENCE_ANCHOR_UNREADABLE


def test_audit_reports_only_problems_in_order(tmp_path):
    write_source(tmp_path, "good.py", "stay\n")
    drift = write_source(tmp_path, "drift.py", "before\n")
    anchor_good = pin_evidence_anchor(tmp_path, "good.py", 1, 1)
    anchor_drift = pin_evidence_anchor(tmp_path, "drift.py", 1, 1)
    anchor_missing = {"file": "gone.py", "lines": [1, 1], "commit": None,
                      "symbol": None, "digest": "sha256:" + "0" * 64}
    drift.write_text("after\n", encoding="utf-8")
    findings = audit_evidence_anchors(tmp_path, [anchor_good, anchor_drift, anchor_missing])
    # fresh 不出条目；漂移为 warning；缺失为 error；保持输入顺序
    assert [item["code"] for item in findings] == [EVIDENCE_ANCHOR_STALE, EVIDENCE_ANCHOR_MISSING]
    assert findings[0]["severity"] == "warning"
    assert findings[1]["severity"] == "error"
    assert findings[0]["sourceRefs"] == ["drift.py#1-1"]


def test_audit_never_writes_or_backfills(tmp_path):
    target = write_source(tmp_path, "a.py", "content\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 1, 1)
    snapshot = dict(anchor)
    before = target.read_bytes()
    audit_evidence_anchors(tmp_path, [anchor, {**anchor, "file": "ghost.py"}])
    assert anchor == snapshot
    assert target.read_bytes() == before


def test_audit_never_echoes_cited_content(tmp_path):
    secret = "PASSWORD=hunter2-secret-value"
    write_source(tmp_path, "a.py", secret + "\n")
    anchor = pin_evidence_anchor(tmp_path, "a.py", 1, 1)
    # 制造漂移，产出带 subject 的 finding
    (tmp_path / "a.py").write_text("changed\n", encoding="utf-8")
    findings = audit_evidence_anchors(tmp_path, [anchor])
    rendered = repr(findings)
    assert "hunter2" not in rendered
    assert "PASSWORD" not in rendered
    assert findings[0]["code"] == EVIDENCE_ANCHOR_STALE


def test_digest_deterministic_across_calls(tmp_path):
    write_source(tmp_path, "a.py", "x\ny\nz\n")
    first = pin_evidence_anchor(tmp_path, "a.py", 1, 3)
    second = pin_evidence_anchor(tmp_path, "a.py", 1, 3)
    assert first["digest"] == second["digest"]
