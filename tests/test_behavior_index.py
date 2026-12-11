"""C13：题库行为溯源（behavior_source / linked_defect）只记录不判定的红灯驱动。

锁死四条契约（对齐 C17 case_lineage 同款范式）：
1. normalize_behavior_source 归一化：None/空/unattributed→UNATTRIBUTED，别名→规范五类，
   未知值去空白小写原样保留（不硬拒，交给 audit）；
2. build_behavior_index 纯记录分布与计数，确定性排序，不改数据；
3. audit_behavior_index 只对「未知来源值」出 report-only warning，合法值与未归源不产条目；
4. 判定与数据不可动：原语绝不回写 case、finding 不进 gate，dict 与 pydantic 对象皆可读。

另锁一条**口径**：显式自造（`synthetic`）是合法值但故意不进权威五类——它单独计数，
不计入 `attributed`，否则「真实来源覆盖率」会把自造掺进分子、把 0% 粉饰成有来源。
"""
from src.engine.behavior_index import (
    BEHAVIOR_SOURCES,
    BEHAVIOR_SOURCE_UNKNOWN,
    SYNTHETIC,
    UNATTRIBUTED,
    audit_behavior_index,
    build_behavior_index,
    normalize_behavior_source,
)


def case(cid, source=None, linked=None):
    item = {"id": cid, "input": "t"}
    if source is not None:
        item["behavior_source"] = source
    if linked is not None:
        item["linked_defect"] = linked
    return item


# ---------------------------- 归一化 ----------------------------

def test_normalize_none_empty_unattributed():
    assert normalize_behavior_source(None) == UNATTRIBUTED
    assert normalize_behavior_source("") == UNATTRIBUTED
    assert normalize_behavior_source("   ") == UNATTRIBUTED
    assert normalize_behavior_source(UNATTRIBUTED) == UNATTRIBUTED


def test_normalize_five_values_pass_through():
    for source in BEHAVIOR_SOURCES:
        assert normalize_behavior_source(source) == source


def test_normalize_case_and_whitespace_insensitive():
    assert normalize_behavior_source("  Requirement ") == "requirement"
    assert normalize_behavior_source("PR") == "pr"


def test_normalize_aliases_map_to_canonical():
    assert normalize_behavior_source("需求") == "requirement"
    assert normalize_behavior_source("缺陷") == "issue"
    assert normalize_behavior_source("bug") == "issue"
    assert normalize_behavior_source("源码") == "source_code"
    assert normalize_behavior_source("test") == "native_test"


def test_normalize_unknown_preserved_not_rejected():
    # 脏值不硬拒：保留去空白小写的原样，交由 audit 报未知，避免拖垮整份数据集加载。
    assert normalize_behavior_source(" Jira ") == "jira"


def test_normalize_synthetic_pass_through():
    assert normalize_behavior_source(SYNTHETIC) == SYNTHETIC
    assert normalize_behavior_source("  Synthetic ") == SYNTHETIC


def test_synthetic_is_not_one_of_authoritative_five():
    # 口径锁：一旦有人把 synthetic 塞进 BEHAVIOR_SOURCES，它就会被算进 attributed，
    # 「真实来源覆盖率」随之把自造冒充成真实来源——这条测试是防那个改动的。
    assert SYNTHETIC not in BEHAVIOR_SOURCES
    assert UNATTRIBUTED not in BEHAVIOR_SOURCES


# ---------------------------- 构图（纯记录） ----------------------------

def test_empty_suite_no_crash():
    index = build_behavior_index([])
    assert index["total"] == 0
    assert index["attributed"] == 0
    assert index["unattributed"] == 0
    assert index["by_source"] == {}


def test_all_unattributed_attributed_zero():
    # 现行 247 条的真实形态：一条没标注 → 全落 unattributed，attributed=0，不崩。
    index = build_behavior_index([case("C-01"), case("C-02")])
    assert index["total"] == 2
    assert index["attributed"] == 0
    assert index["unattributed"] == 2
    assert index["unknown"] == 0
    assert index["by_source"][UNATTRIBUTED] == ["C-01", "C-02"]


def test_attributed_distribution_and_linked_count():
    index = build_behavior_index([
        case("C-01", "requirement"),
        case("C-02", "需求"),            # 别名归一到 requirement
        case("C-03", "issue", ["owner/repo#1"]),
        case("C-04"),                    # 未归源
    ])
    assert index["attributed"] == 3
    assert index["unattributed"] == 1
    assert index["unknown"] == 0
    assert index["by_source"]["requirement"] == ["C-01", "C-02"]
    assert index["linked_defect_count"] == 1


def test_unknown_source_counted_separately():
    index = build_behavior_index([case("C-01", "jira")])
    assert index["attributed"] == 0
    assert index["unknown"] == 1
    assert index["by_source"]["jira"] == ["C-01"]


def test_build_is_deterministic_across_input_order():
    a = build_behavior_index([case("C-01", "issue"), case("C-02", "requirement")])
    b = build_behavior_index([case("C-02", "requirement"), case("C-01", "issue")])
    assert list(a["by_source"]) == list(b["by_source"])
    assert a["by_source"] == b["by_source"]


def test_build_does_not_mutate_cases():
    cases = [case("C-01", "issue", ["x#1"]), case("C-02")]
    snapshot = [dict(c) for c in cases]
    build_behavior_index(cases)
    assert cases == snapshot


def test_synthetic_counted_separately_not_attributed():
    index = build_behavior_index([
        case("C-01", SYNTHETIC),
        case("C-02", "issue"),
        case("C-03"),                    # 未归源
        case("C-04", "jira"),            # 未知值
    ])
    # 自造既不算真实来源，也不算未知值：它只是把「没查」和「查过、确实自造」分开。
    assert index["synthetic"] == 1
    assert index["attributed"] == 1
    assert index["unattributed"] == 1
    assert index["unknown"] == 1
    assert index["by_source"][SYNTHETIC] == ["C-01"]


def test_counts_partition_total():
    # 四个计数互斥且完备：任何一条用例只落一个桶，相加恒等于 total。
    index = build_behavior_index([
        case("C-01", "requirement"),
        case("C-02", SYNTHETIC),
        case("C-03"),
        case("C-04", "confluence"),
    ])
    assert index["attributed"] + index["unattributed"] + index["synthetic"] + index["unknown"] == index["total"]


def test_synthetic_bucket_sorted_deterministically():
    a = build_behavior_index([case("C-02", SYNTHETIC), case("C-01", SYNTHETIC)])
    b = build_behavior_index([case("C-01", SYNTHETIC), case("C-02", SYNTHETIC)])
    assert a["by_source"][SYNTHETIC] == ["C-01", "C-02"]
    assert a["by_source"] == b["by_source"]


# ---------------------------- 完整性报告（只报问题） ----------------------------

def test_valid_and_empty_no_findings():
    findings = audit_behavior_index([
        case("C-01", "requirement"),
        case("C-02", "native_test"),
        case("C-03"),                    # 未归源不算异常
    ])
    assert findings == []


def test_synthetic_is_valid_no_findings():
    # 显式自造是合法取值：不得被当成「取值越界」报 warning，否则整批自造用例会刷噪声。
    findings = audit_behavior_index([case("C-01", SYNTHETIC), case("C-02", " Synthetic ")])
    assert findings == []


def test_unknown_source_reported_as_warning():
    findings = audit_behavior_index([case("C-01", "confluence")])
    assert [f["code"] for f in findings] == [BEHAVIOR_SOURCE_UNKNOWN]
    assert findings[0]["severity"] == "warning"
    assert findings[0]["subject"] == "C-01"


def test_findings_sorted_deterministically():
    findings = audit_behavior_index([
        case("C-03", "slack"),
        case("C-01", "email"),
        case("C-02", "requirement"),
    ])
    assert [f["subject"] for f in findings] == ["C-01", "C-03"]


def test_findings_shape():
    findings = audit_behavior_index([case("C-01", "confluence")])
    for finding in findings:
        assert set(finding) >= {"severity", "code", "subject", "sourceRefs", "confidence"}


def test_audit_does_not_mutate_cases():
    cases = [case("C-01", "confluence")]
    snapshot = [dict(c) for c in cases]
    audit_behavior_index(cases)
    assert cases == snapshot


def test_accepts_objects_with_attribute():
    class Case:
        def __init__(self, cid, source=None, linked=None):
            self.id = cid
            self.input = "t"
            if source is not None:
                self.behavior_source = source
            if linked is not None:
                self.linked_defect = linked

    index = build_behavior_index([Case("C-01", "requirement"), Case("C-02", None, ["y#2"])])
    assert index["attributed"] == 1
    assert index["by_source"]["requirement"] == ["C-01"]
    assert index["linked_defect_count"] == 1
