"""C17：用例谱系（derived_from）——只记录、不判定（report-only 原语）。

为什么要这一层
--------------
数据集代际（`src/engine/lineage.py`）钉的是**整份 suite** 的指纹；但"这条用例是从哪条
派生来的"是**另一层谱系**（06 §C17 明确"别和 dataset epoch 混"）。它也是 C21/M03
（trace→case 沉淀）落地后必须能追溯的前置：一条新用例声称自己派生自 `C-07`，就得把这层
父子关系记下来，将来"母题被否决时子题该不该一起退役"才有据可查。

口径严格守住三件事（对齐 CCF C17「先只记录谱系，Lineage 层判定等有人做再说」）：

1. **绝不回写用例数据**：原语只读消费 `derived_from`。把字段写进
   `cases/curated_cases.jsonl` 会动 `dataset_sha256` → 触发切代，违反 P0 的"不切代"
   硬约束——所以这里只在内存构图，历史与现行批不受任何影响；
2. **不进判定链**：不改 gate 结论、通过率、排名、`case_status`，也不因谱系畸形去否决
   任何用例（04 §RM-10：C12/C17 相邻但独立，不进判定链）；
3. **只报谱系数据自身的畸形**：合法谱系不产条目；悬空父、自派生、环、重复 id 出
   report-only 同族 finding（与 C06/C07/C12 共用 finding 形状），供人审阅后另立评审处置。

边界：不含 `case_status` 三态与 `peak_risk`/`time_to_failure`/`recovery_latency`——那些
要么归 K19（真缺口）、要么属判定层，均待有人做时再接。
"""
from __future__ import annotations

from typing import Dict, Iterable, List

# 独立 schema：可被报告或台账原样携带。
CASE_LINEAGE_SCHEMA = "1.0"
DERIVED_FROM_FIELD = "derived_from"

# finding 码：全大写，与 C06/C07/C12 同族；除重复 id 外均为 warning。
LINEAGE_SELF_DERIVED = "LINEAGE_SELF_DERIVED"
LINEAGE_DANGLING_PARENT = "LINEAGE_DANGLING_PARENT"
LINEAGE_CYCLE = "LINEAGE_CYCLE"
LINEAGE_DUPLICATE_ID = "LINEAGE_DUPLICATE_ID"


def _get(case, key: str, default=None):
    """同时吃 pydantic 用例对象与裸 dict——与 case_lint 同款容错，不绑 schema 版本。"""
    if isinstance(case, dict):
        return case.get(key, default)
    return getattr(case, key, default)


def _case_id(case) -> str:
    return str(_get(case, "id") or "<unknown>")


def normalize_derived_from(value) -> List[str]:
    """把 derived_from 归一成有序去重的字符串列表。

    None／空串／空集合 → []；单个字符串 → [该串]；list／tuple／set → 逐项转串、
    去空白、按首次出现保序去重。不猜类型、不抛异常——判定层留待以后。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        raw_items = list(value)
    else:
        raw_items = [value]
    out: List[str] = []
    seen = set()
    for item in raw_items:
        if item is None:
            continue
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def _finding(severity: str, code: str, message: str, subject: str, refs: Iterable[str]) -> dict:
    return {
        "severity": severity,
        "code": code,
        "message": message,
        "subject": subject,
        "sourceRefs": [str(ref) for ref in refs],
        "confidence": "high",
    }


def _merged_derived_map(cases: Iterable) -> Dict[str, List[str]]:
    """按 case id 合并 derived_from（重复 id 的派生边取并集，保序去重）。"""
    derived: Dict[str, List[str]] = {}
    for case in cases:
        cid = _case_id(case)
        edges = normalize_derived_from(_get(case, DERIVED_FROM_FIELD))
        merged = derived.setdefault(cid, [])
        for parent in edges:
            if parent not in merged:
                merged.append(parent)
    return derived


def build_case_lineage(cases: Iterable) -> dict:
    """纯记录地构出用例父子谱系图（不判定、不回写用例数据）。

    - `nodes`：所有 case id（有序去重）；
    - `parents`/`children`：声明出来的派生边（父可悬空，原样记录不裁剪）；
    - `roots`：没有声明任何父节点的 node（谱系起点）；
    - `edges`：派生边总数。
    """
    ids = [_case_id(case) for case in cases]
    nodes = sorted(set(ids))
    derived = _merged_derived_map(cases)
    children: Dict[str, set] = {}
    for child, parents in derived.items():
        for parent in parents:
            children.setdefault(parent, set()).add(child)
    return {
        "schema": CASE_LINEAGE_SCHEMA,
        "nodes": nodes,
        "parents": {cid: derived[cid] for cid in sorted(derived) if derived[cid]},
        "children": {parent: sorted(kids) for parent, kids in sorted(children.items())},
        "roots": [node for node in nodes if not derived.get(node)],
        "edges": sum(len(v) for v in derived.values()),
    }


def _find_cycles(nodes: List[str], graph: Dict[str, List[str]]) -> List[List[str]]:
    """在"父与子都是已知 node"的子图里找环（自环由 SELF_DERIVED 负责，这里排除）。

    返回每个含环的强连通分量（size≥2）的成员列表，按成员排序保证确定性。
    """
    color: Dict[str, int] = {n: 0 for n in nodes}  # 0=white 1=grey 2=black
    in_stack: List[str] = []
    cycles: List[List[str]] = []
    seen_sets = []

    def visit(node: str):
        color[node] = 1
        in_stack.append(node)
        for parent in graph.get(node, []):
            if parent == node or parent not in color:
                continue  # 自环或悬空父：不在环检测范围
            if color[parent] == 1:
                # 回边：截取栈中 parent..node 这一段即一个环
                idx = in_stack.index(parent)
                member = sorted(in_stack[idx:])
                if member not in seen_sets:
                    seen_sets.append(member)
                    cycles.append(member)
            elif color[parent] == 0:
                visit(parent)
        in_stack.pop()
        color[node] = 2

    for node in nodes:
        if color[node] == 0:
            visit(node)
    return cycles


def audit_case_lineage(cases: Iterable) -> List[dict]:
    """报告谱系数据自身的畸形（只报问题，不判定、不改数据、不进 gate）。

    finding 顺序确定：重复 id（sorted）→ 各 node 的自派生／悬空父（按 node 与父顺序）
    → 环（按成员）。合法谱系返回 []。
    """
    ids = [_case_id(case) for case in cases]
    node_set = set(ids)
    derived = _merged_derived_map(cases)
    findings: List[dict] = []

    # 重复 id：谱系身份不唯一（error）
    seen: set = set()
    dups: set = set()
    for cid in ids:
        if cid in seen:
            dups.add(cid)
        seen.add(cid)
    for cid in sorted(dups):
        findings.append(_finding(
            "error", LINEAGE_DUPLICATE_ID,
            f"用例 id {cid} 在集合里出现多次：谱系身份不唯一，父子边无法归属",
            cid, [f"case:{cid}"]))

    # 自派生 + 悬空父（按 node 与声明顺序）
    for cid in sorted(derived):
        parents = derived[cid]
        if cid in parents:
            findings.append(_finding(
                "warning", LINEAGE_SELF_DERIVED,
                f"用例 {cid} 声称派生自自身：派生关系不成立",
                cid, [f"case:{cid}"]))
        for parent in parents:
            if parent != cid and parent not in node_set:
                findings.append(_finding(
                    "warning", LINEAGE_DANGLING_PARENT,
                    f"用例 {cid} 的 derived_from 指向不存在的用例 {parent}："
                    f"谱系断链，母题退役时无法回溯影响",
                    cid, [f"case:{cid}", f"case:{parent}"]))

    # 环（仅在父子皆为已知 node 的子图内）
    graph = {cid: [p for p in derived.get(cid, []) if p in node_set] for cid in node_set}
    for member in _find_cycles(sorted(node_set), graph):
        findings.append(_finding(
            "warning", LINEAGE_CYCLE,
            f"用例派生关系成环（{' → '.join(member)}）：谱系无起点，无法判定谁派生自谁",
            member[0], [f"case:{m}" for m in member]))

    return findings
