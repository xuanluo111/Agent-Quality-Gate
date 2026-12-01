"""C17：用例谱系（derived_from）只记录不判定的红灯驱动。

锁死四条契约：
1. derived_from 归一化（None/空→[]，str→[str]，list 去空保序去重），只读消费；
2. build_case_lineage 纯记录父子图与根，不判定、不改数据（无 derived_from 全为根）；
3. audit_case_lineage 只对谱系数据自身的畸形（悬空父、自派生、环、重复 id）出
   report-only 同族 finding，合法谱系不产条目；
4. 判定与数据不可动：原语绝不回写 case、不碰 case_status、finding 不进 gate。
"""
from src.engine.case_lineage import (
    LINEAGE_CYCLE,
    LINEAGE_DANGLING_PARENT,
    LINEAGE_DUPLICATE_ID,
    LINEAGE_SELF_DERIVED,
    audit_case_lineage,
    build_case_lineage,
    normalize_derived_from,
)


def case(cid, derived=None):
    item = {"id": cid, "input": "t"}
    if derived is not None:
        item["derived_from"] = derived
    return item


# ---------------------------- 归一化 ----------------------------

def test_normalize_none_and_empty_to_list():
    assert normalize_derived_from(None) == []
    assert normalize_derived_from("") == []
    assert normalize_derived_from([]) == []


def test_normalize_single_string_to_list():
    assert normalize_derived_from("C-01") == ["C-01"]


def test_normalize_list_filters_empty_and_dedups_preserving_order():
    assert normalize_derived_from(["C-01", "", None, "C-02", "C-01"]) == ["C-01", "C-02"]


def test_normalize_accepts_tuple():
    assert normalize_derived_from(("C-01", "C-02")) == ["C-01", "C-02"]


# ---------------------------- 构图（纯记录） ----------------------------

def test_no_derived_all_roots():
    lineage = build_case_lineage([case("C-01"), case("C-02")])
    assert lineage["nodes"] == ["C-01", "C-02"]
    assert lineage["parents"] == {}
    assert set(lineage["roots"]) == {"C-01", "C-02"}
    assert lineage["edges"] == 0


def test_derived_edge_records_parent_and_child():
    lineage = build_case_lineage([case("C-01"), case("C-02", "C-01")])
    assert lineage["parents"] == {"C-02": ["C-01"]}
    assert lineage["children"] == {"C-01": ["C-02"]}
    assert lineage["roots"] == ["C-01"]
    assert lineage["edges"] == 1


def test_multi_parent_child():
    lineage = build_case_lineage(
        [case("C-01"), case("C-02"), case("C-03", ["C-01", "C-02"])])
    assert lineage["parents"]["C-03"] == ["C-01", "C-02"]
    assert lineage["roots"] == ["C-01", "C-02"]


def test_build_is_deterministic_across_input_order():
    a = build_case_lineage([case("C-01"), case("C-02", "C-01")])
    b = build_case_lineage([case("C-02", "C-01"), case("C-01")])
    assert a["nodes"] == b["nodes"]
    assert a["parents"] == b["parents"]
    assert a["roots"] == b["roots"]


def test_build_does_not_mutate_cases():
    cases = [case("C-01"), case("C-02", "C-01")]
    snapshot = [dict(c) for c in cases]
    build_case_lineage(cases)
    assert cases == snapshot  # 原语只读，不回写 derived_from 之外的任何东西


# ---------------------------- 完整性报告（只报问题） ----------------------------

def test_clean_lineage_no_findings():
    findings = audit_case_lineage([case("C-01"), case("C-02", "C-01")])
    assert findings == []


def test_dangling_parent_recorded():
    findings = audit_case_lineage([case("C-02", "C-99")])
    assert [f["code"] for f in findings] == [LINEAGE_DANGLING_PARENT]
    assert findings[0]["subject"] == "C-02"
    assert findings[0]["severity"] == "warning"


def test_self_derived_recorded():
    findings = audit_case_lineage([case("C-01", "C-01")])
    codes = [f["code"] for f in findings]
    assert LINEAGE_SELF_DERIVED in codes


def test_cycle_recorded():
    findings = audit_case_lineage([case("C-01", "C-02"), case("C-02", "C-01")])
    codes = [f["code"] for f in findings]
    assert LINEAGE_CYCLE in codes
    assert all(f["severity"] == "warning" for f in findings if f["code"] == LINEAGE_CYCLE)


def test_duplicate_id_is_error():
    findings = audit_case_lineage([case("C-01"), case("C-01")])
    dup = [f for f in findings if f["code"] == LINEAGE_DUPLICATE_ID]
    assert len(dup) == 1
    assert dup[0]["severity"] == "error"
    assert dup[0]["subject"] == "C-01"


def test_findings_shape_and_no_content():
    findings = audit_case_lineage([case("C-02", "C-99")])
    assert findings
    for finding in findings:
        assert set(finding) >= {"severity", "code", "subject", "sourceRefs", "confidence"}
        assert "input" not in finding and "t" not in str(finding.get("evidence", ""))


def test_audit_does_not_mutate_cases():
    cases = [case("C-01"), case("C-02", "C-01")]
    snapshot = [dict(c) for c in cases]
    audit_case_lineage(cases)
    assert cases == snapshot


def test_accepts_objects_with_attribute():
    class Case:
        def __init__(self, cid, derived=None):
            self.id = cid
            self.input = "t"
            if derived is not None:
                self.derived_from = derived

    lineage = build_case_lineage([Case("C-01"), Case("C-02", "C-01")])
    assert lineage["parents"] == {"C-02": ["C-01"]}
