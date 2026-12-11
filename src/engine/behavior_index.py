"""C13：题库行为溯源索引（behavior_index）——只记录、不判定（report-only 原语）。

为什么要这一层
--------------
`cases/*.jsonl` 的 `source` 字段装的是「生成批次」（curated-v1／regression／isaca-c6…），
不是「这道题源自哪条真实行为」。CCF 清单 C13 要的是一张「题 ← 真实行为」的可查索引：
需求／Issue／PR／源码／原生测试五类来源，加一条 `linked_defect` 指回真实缺陷。它是「题库代谢」
（新增特性／修复缺陷两类集中，别只追覆盖面）的地基。

口径严格守住三件事（对齐 C17 `case_lineage.py` 的 report-only 范式）：

1. **绝不回写用例数据**：原语只读消费 `behavior_source`／`linked_defect`。把值写进
   `cases/core_suite.jsonl` 会动 `dataset_sha256` → 触发切代（违反纪律 2）——所以这里只在内存
   聚合，历史与现行批不受影响；schema 里两字段默认空、空值不序列化，也不改指纹。
2. **不进判定链**：不改 gate 结论、通过率、排名，也不因某个来源未归就否决用例。
3. **不臆造每条的行为来源**：存量用例 `behavior_source` 全空 → 索引如实显示「未归源」，
   待拿到外部参照（如 TestBench）或人工逐条给定再填。本模块只是容器与聚合器，不产数据。
   显式自造的用例标 `synthetic`——它把「没查」和「查过了，确实是自造」分开，但**不计入
   `attributed`**：归源覆盖率量的是「题←真实行为」，把自造算进分子会把 0% 伪装成有真实来源。

边界：`behavior_source` 的**取值枚举**（CCF 权威五类）在本模块单点定义，schema 不重复一份
（同 `isaca_controls` 不在 schema 内枚举的口径，避免条目增删时两处漂移）。石琳六阶段 E/F
半句到位前，五类取值的精确边界留白——容器先按权威五枚举落地，未知值只报不判。`synthetic`
是本模块为「显式自造」另立的第六个合法值，同样单点定义在此，不进权威五类。
"""
from __future__ import annotations

from typing import Dict, Iterable, List

# 独立 schema：可被报告或台账原样携带。1.1 相对 1.0 只多一个 `synthetic` 计数字段（向后兼容）。
BEHAVIOR_INDEX_SCHEMA = "1.1"

BEHAVIOR_SOURCE_FIELD = "behavior_source"
LINKED_DEFECT_FIELD = "linked_defect"

# 诚实缺省：没标注行为来源的用例落这一类，不等于「不属于任何来源」。
UNATTRIBUTED = "unattributed"

# CCF 权威五类来源（00 §C13＝石琳①★④）：需求 / Issue / PR / 源码 / 原生测试。
BEHAVIOR_SOURCES = ("requirement", "issue", "pr", "source_code", "native_test")

# 显式自造：题目由作者构造、不源自任何真实行为。合法取值，但**故意不进 BEHAVIOR_SOURCES**——
# 进五类就会落进 `attributed`，把「真实来源覆盖率」的分子掺进自造，等于把 0% 粉饰成有来源。
SYNTHETIC = "synthetic"

# audit 的合法值全集：五类真实来源 + 诚实缺省 + 显式自造。落在这之外的才算未知值。
_KNOWN_SOURCES = frozenset(BEHAVIOR_SOURCES) | {UNATTRIBUTED, SYNTHETIC}

# 常见书写别称 → 规范枚举。只做宽松归一，未列出的按原样保留（由 audit 报未知值）。
_SOURCE_ALIASES = {
    "需求": "requirement",
    "缺陷": "issue",
    "问题": "issue",
    "源码": "source_code",
    "源代码": "source_code",
    "原生测试": "native_test",
    "自带测试": "native_test",
    "test": "native_test",
    "bug": "issue",
}

# finding 码：全大写，与 C06/C07/C12/C17 同族；未知来源仅 warning（只报不判）。
BEHAVIOR_SOURCE_UNKNOWN = "BEHAVIOR_SOURCE_UNKNOWN"


def _get(case, key: str, default=None):
    """同时吃 pydantic 用例对象与裸 dict——与 case_lineage 同款容错，不绑 schema 版本。"""
    if isinstance(case, dict):
        return case.get(key, default)
    return getattr(case, key, default)


def _case_id(case) -> str:
    return str(_get(case, "id") or "<unknown>")


def normalize_behavior_source(value) -> str:
    """把 behavior_source 归一成规范枚举串；空／None → `unattributed`。

    小写去空白后：命中别名表则映射到规范值；命中五类或 `synthetic` 则原样；否则保留去空白
    小写的原值（交给 `audit_behavior_index` 报未知，不在这里硬拒，避免脏值拖垮整份数据集）。
    """
    if value is None:
        return UNATTRIBUTED
    text = str(value).strip().lower()
    if not text or text == UNATTRIBUTED:
        return UNATTRIBUTED
    if text in _SOURCE_ALIASES:
        return _SOURCE_ALIASES[text]
    return text


def _linked_defects(case) -> List[str]:
    raw = _get(case, LINKED_DEFECT_FIELD)
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(x).strip() for x in raw]
    else:
        items = [str(raw).strip()]
    seen = set()
    out: List[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def build_behavior_index(cases: Iterable) -> dict:
    """纯记录地把用例按行为来源聚成索引（不判定、不回写用例数据、顺序确定）。

    返回：
    - `total`：用例数；
    - `attributed`／`unattributed`／`synthetic`／`unknown`：已归五类真实来源／未归源／显式自造／
      既非五类也非自造的未知来源计数；四者相加恒等于 `total`；
    - `by_source`：来源 → 有序 case id（覆盖五类中出现的＋`synthetic`＋未知值＋`unattributed`）；
    - `linked_defect_count`：声明了 `linked_defect` 的用例数（题←真实缺陷的覆盖率分子）。
    """
    buckets: Dict[str, List[str]] = {}
    attributed = unattributed = unknown = linked = synthetic = 0
    for case in cases:
        cid = _case_id(case)
        source = normalize_behavior_source(_get(case, BEHAVIOR_SOURCE_FIELD))
        buckets.setdefault(source, []).append(cid)
        if source == UNATTRIBUTED:
            unattributed += 1
        elif source == SYNTHETIC:
            synthetic += 1
        elif source in BEHAVIOR_SOURCES:
            attributed += 1
        else:
            unknown += 1
        if _linked_defects(case):
            linked += 1
    by_source = {key: sorted(buckets[key]) for key in sorted(buckets)}
    return {
        "schema": BEHAVIOR_INDEX_SCHEMA,
        "total": sum(len(v) for v in buckets.values()),
        "attributed": attributed,
        "unattributed": unattributed,
        "synthetic": synthetic,
        "unknown": unknown,
        "by_source": by_source,
        "linked_defect_count": linked,
    }


def _finding(severity: str, code: str, message: str, subject: str, refs: Iterable[str]) -> dict:
    return {
        "severity": severity,
        "code": code,
        "message": message,
        "subject": subject,
        "sourceRefs": [str(ref) for ref in refs],
        "confidence": "high",
    }


def audit_behavior_index(cases: Iterable) -> List[dict]:
    """报告行为来源字段自身的异常（只报问题，不判定、不改数据、不进 gate）。

    目前唯一异常是**未知来源值**（非空、归一后既不在五类、也不是 `unattributed` 或
    `synthetic`）——提示取值可能是笔误或石琳六阶段未拍全前不该出现的新类。合法值、
    显式自造与未归源（空）都不产条目。finding 按 case id 升序，保证确定性。
    """
    findings: List[dict] = []
    for case in cases:
        cid = _case_id(case)
        raw = _get(case, BEHAVIOR_SOURCE_FIELD)
        source = normalize_behavior_source(raw)
        if source not in _KNOWN_SOURCES:
            findings.append(_finding(
                "warning", BEHAVIOR_SOURCE_UNKNOWN,
                f"用例 {cid} 的 behavior_source={source!r} 不在权威五类"
                f"（{', '.join(BEHAVIOR_SOURCES)}）或显式自造（{SYNTHETIC}）内："
                f"可能是笔误，或分类学尚未拍全",
                cid, [f"case:{cid}"]))
    findings.sort(key=lambda f: (f["subject"], f["code"]))
    return findings
