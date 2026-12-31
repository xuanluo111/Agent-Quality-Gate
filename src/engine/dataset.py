import hashlib
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from pydantic import ValidationError

from src.engine.lineage import EPOCH_PREFIX_LEN
from src.engine.tools import resolve_case_tools
from src.models.schema import TestCase

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
DIFFICULTY_RANK = {"easy": 0, "medium": 1, "hard": 2, "unclassified": 3}
UNCLASSIFIED_DIFFICULTY = "unclassified"

# 语料本体：所有派生视图（smoke / 探针集 / curated 切片）都由它生成，
# 代际锚点只认它的指纹。声明视图所属代际时以此为准。
CORPUS_PATH = "cases/core_suite.jsonl"


def case_ids(path: str | Path) -> set:
    """原始行里的 case id 集合（轻量读取，不做 schema 校验、不去重）。

    只用于「这个文件是不是语料的子集」这一件事，所以宁可读得粗：任何一行解析失败
    就丢掉那一行，由调用方通过空集/子集判定退回「不声明」。
    """
    ids = set()
    try:
        records, _ = read_jsonl(path)
    except OSError:
        return ids
    for record in records:
        case_id = record.get("id") or record.get("case_id")
        if case_id:
            ids.add(str(case_id))
    return ids


def declared_generation_for_view(
    view_path: str | Path, corpus_path: str | Path = CORPUS_PATH
) -> str:
    """子集视图所属的语料代际；判定不成立时返回空串（绝不猜）。

    为什么需要：`cases/smoke.jsonl` 这类视图是语料的派生产物，文件指纹与语料不同。
    带 publish 跑一次，台账就把顶层 `dataset_epoch` 钉成视图指纹，伪造一次代际切换；
    下一次语料全量批再切回来时，跨代劣化护栏（同一代内 `resolved -> open` 才算劣化）
    被整体冲掉，真实劣化会伪装成「新一轮基线」。

    判定口径（三条都满足才声明）：
    1. 视图不是语料本身（是本身则自身指纹即代际，无需声明）；
    2. 语料文件存在且能算出指纹；
    3. 视图的 case id **非空且全量落在语料 case id 内**。第 3 条是硬门槛：
       `cases/regression.jsonl` 里有语料之外的历史用例（如 `PB-INT-099`），
       它不属于当代语料视图，必须由调用方显式声明或不声明，自动逻辑不能替它背书。
    """
    view = Path(view_path)
    corpus = Path(corpus_path)
    if not corpus.is_file():
        return ""
    try:
        if view.resolve() == corpus.resolve():
            return ""
    except OSError:
        return ""
    view_ids = case_ids(view)
    if not view_ids:
        return ""
    if not view_ids <= case_ids(corpus):
        return ""
    return dataset_sha256(corpus)[:EPOCH_PREFIX_LEN]


def read_jsonl(path: str | Path) -> Tuple[List[dict], List[dict]]:
    records: List[dict] = []
    errors: List[dict] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            stripped = line.strip()
            if not stripped:
                continue
            if not stripped.startswith("{"):
                errors.append({"line": line_number, "error": "不是 JSON 对象"})
                continue
            try:
                record = json.loads(stripped)
                if not isinstance(record, dict):
                    raise ValueError("JSON 顶层不是对象")
                records.append(record)
            except Exception as exc:
                errors.append({"line": line_number, "error": str(exc)})
    return records, errors


def load_cases(path: str | Path, dedupe: bool = True) -> Tuple[List[TestCase], dict]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"数据集不存在: {path}")
    records, parse_errors = read_jsonl(path)
    cases: List[TestCase] = []
    validation_errors: List[dict] = []
    missing_sensitivity = 0
    for index, record in enumerate(records, 1):
        if not record.get("data_sensitivity"):
            missing_sensitivity += 1
        try:
            cases.append(TestCase(**record))
        except ValidationError as exc:
            validation_errors.append({"line": index, "error": exc.errors(include_url=False)})
        except Exception as exc:
            validation_errors.append({"line": index, "error": str(exc)})

    duplicates = 0
    conflicts: List[str] = []
    if dedupe:
        cases, dedupe_report = dedupe_cases_detailed(cases)
        duplicates = dedupe_report["duplicates"]
        conflicts = dedupe_report["conflicts"]

    # 单轮输入下没有“改口前”，correction_round>1 只会把前 N-1 次工具调用排除在污染
    # 扫描之外：如果交付物的写入正好落在被豁免的步数里，脏值就漏判了。
    warnings = [
        {
            "id": case.id,
            "warning": (
                "correction_round>1 需要多轮用户输入才有意义；"
                "单轮用例会漏扫前 N-1 次工具调用"
            ),
        }
        for case in cases
        if int(getattr(case, "correction_round", 1) or 1) > 1
    ]

    report = {
        "path": str(path),
        "raw_records": len(records),
        "loaded_cases": len(cases),
        "parse_errors": parse_errors,
        "validation_errors": validation_errors,
        "warnings": warnings,
        "duplicates": duplicates,
        "duplicate_conflicts": conflicts,
        "missing_sensitivity": missing_sensitivity,
        "dataset_sha256": dataset_sha256(path),
    }
    return cases, report


def dataset_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_jsonl(path: str | Path, cases: Iterable[TestCase]) -> int:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with open(target, "w", encoding="utf-8") as handle:
        for case in cases:
            handle.write(json.dumps(case.model_dump(), ensure_ascii=False) + "\n")
            count += 1
    return count


def dedupe_cases_detailed(cases: Iterable[TestCase]) -> Tuple[List[TestCase], dict]:
    """按 id 保留首条去重，并逐条说清丢了哪一行、丢的是不是同一份内容。

    只回一个数字是不够的：同 id 但内容不同的两条是两套场景，去重只能保一条，
    另一套就此消失。这种情况必须单列成 `conflicts` 让人去改 id，而不是静默吞掉。
    """
    items = list(cases)
    seen_ids: Dict[str, TestCase] = {}
    seen_inputs: Dict[str, TestCase] = {}
    unique: List[TestCase] = []
    dropped: List[dict] = []
    for line, case in enumerate(items, 1):
        input_hash = hashlib.sha256(case.input.strip().encode("utf-8")).hexdigest()
        if case.id in seen_ids:
            kept, reason = seen_ids[case.id], "duplicate_id"
        elif input_hash in seen_inputs:
            kept, reason = seen_inputs[input_hash], "duplicate_input"
        else:
            seen_ids[case.id] = case
            seen_inputs[input_hash] = case
            unique.append(case)
            continue
        dropped.append(
            {
                "line": line,
                "id": case.id,
                "reason": reason,
                "kept_id": kept.id,
                "identical": case.model_dump() == kept.model_dump(),
            }
        )
    # 只有同 id 且内容不同才算冲突：同内容重复是脏数据，不同内容是不同的用例。
    conflicts = sorted({item["id"] for item in dropped if item["reason"] == "duplicate_id" and not item["identical"]})
    report = {
        "total": len(items),
        "unique": len(unique),
        "duplicates": len(dropped),
        "duplicate_ids": sorted({item["id"] for item in dropped if item["reason"] == "duplicate_id"}),
        "conflicts": conflicts,
        "dropped": dropped,
    }
    return unique, report


def dedupe_cases(cases: Iterable[TestCase]) -> Tuple[List[TestCase], int]:
    unique, report = dedupe_cases_detailed(cases)
    return unique, report["duplicates"]


def duplicate_id_report(path: str | Path) -> dict:
    """直接数原始行里的重复 id：`load_cases` 会去重，看不出去重前的文件有多脏。

    只读不改，所以既能当写入前后的校验，也能在自检里当断言。
    """
    path = Path(path)
    counts: Dict[str, int] = {}
    rows = 0
    missing_id = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rows += 1
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            missing_id += 1
            continue
        case_id = record.get("id")
        if not case_id:
            missing_id += 1
            continue
        counts[str(case_id)] = counts.get(str(case_id), 0) + 1
    duplicates = {case_id: count for case_id, count in counts.items() if count > 1}
    return {
        "path": str(path),
        "rows": rows,
        "unique_ids": len(counts),
        "duplicate_ids": duplicates,
        "duplicates": sum(count - 1 for count in duplicates.values()),
        "missing_id": missing_id,
    }


def _difficulty_bucket(case: TestCase) -> str:
    """缺省难度是独立的兼容桶，不能冒充已标注的 medium。"""
    return case.difficulty or UNCLASSIFIED_DIFFICULTY


def _stratum_key(case: TestCase) -> Tuple[str, str, str]:
    return case.category, case.severity, _difficulty_bucket(case)


def _stratum_sort_key(key: Tuple[str, str, str]) -> tuple:
    category, severity, difficulty = key
    return category, SEVERITY_RANK.get(severity, 9), DIFFICULTY_RANK.get(difficulty, 9), difficulty


def _allocate_quotas(groups: dict, limit: int, ordered_keys: list) -> dict:
    """最大余数配额；名额足够时先给每个桶保底一条。

    ordered_keys 同时决定覆盖优先级与余数并列时的先后，禁止依赖 dict/set 遍历顺序。
    """
    population = sum(len(group) for group in groups.values())
    priority = {key: index for index, key in enumerate(ordered_keys)}
    quotas = {key: 0 for key in ordered_keys}
    if limit >= len(ordered_keys):
        quotas = {key: 1 for key in ordered_keys}
        for key in ordered_keys:
            quotas[key] = max(quotas[key], limit * len(groups[key]) // population)

        while sum(quotas.values()) > limit:
            candidates = [key for key in ordered_keys if quotas[key] > 1]
            largest = max(
                candidates,
                key=lambda key: (quotas[key], limit * len(groups[key]) - quotas[key] * population),
            )
            quotas[largest] -= 1
    else:
        for key in ordered_keys[:limit]:
            quotas[key] = 1

    while sum(quotas.values()) < limit:
        candidates = [key for key in ordered_keys if quotas[key] < len(groups[key])]
        largest = max(
            candidates,
            key=lambda key: (limit * len(groups[key]) - quotas[key] * population, -priority[key]),
        )
        quotas[largest] += 1
    return quotas


def _sampling_audit(cases: List[TestCase], selected: List[TestCase], quotas: dict, method: str, seed: int) -> dict:
    population = Counter(_stratum_key(case) for case in cases)
    actual = Counter(_stratum_key(case) for case in selected)
    strata = []
    uncovered = []
    for key in sorted(population, key=_stratum_sort_key):
        category, severity, difficulty = key
        quota = quotas.get(key, population[key])
        row = {
            "category": category,
            "severity": severity,
            "difficulty": difficulty,
            "population": population[key],
            "quota": quota,
            "actual": actual[key],
            "covered": actual[key] > 0,
            "uncovered": actual[key] == 0,
        }
        strata.append(row)
        if row["uncovered"]:
            uncovered.append({"category": category, "severity": severity, "difficulty": difficulty})
    return {
        "method": method,
        "seed": seed,
        "population": len(cases),
        "sample": len(selected),
        "by_category": dict(sorted(Counter(case.category for case in selected).items())),
        "by_severity": dict(sorted(Counter(case.severity for case in selected).items())),
        "by_difficulty": dict(sorted(Counter(_difficulty_bucket(case) for case in selected).items())),
        "strata": strata,
        "uncovered_strata": uncovered,
        "selected_ids": [case.id for case in selected],
    }


def ledger_failure_weights(ledger: dict, model: str | None = None) -> Dict[str, dict]:
    """FS-12：把风险台账按题聚合成本轮抽样的历史失败事实与可复算权重。

    权重只用台账既有事实（`occurrences` 跨模型累计），不引入人工偏好：

        weight = 1 + ln(1 + occurrences_all) + ln(1 + occurrences_model)

    - `occurrences_all`：该题在**全部模型**上的累计失败次数——跨模型难度代理；
    - `occurrences_model`：该题在**本轮被测模型**上的累计失败次数——单模型弱项代理。

    取对数是为了压住「赢者通吃」：出事越多次权重越高，但单题不会吃光抽样预算。
    台账只记失败条目，没出过事的题天然不在此表内、按权重 1 处理；
    台账跨代际累计（同 case_id 的题面在代际间基本稳定），按「历史」口径求和。
    """
    entries = ledger.get("entries") or {}
    target = str(model or "").strip().casefold()
    facts: Dict[str, dict] = {}
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        case_id = str(entry.get("case_id") or "")
        try:
            occurrences = int(entry.get("occurrences") or 0)
        except (TypeError, ValueError):
            continue
        if not case_id or occurrences <= 0:
            continue
        fact = facts.setdefault(case_id, {"occurrences_all": 0, "occurrences_model": 0})
        fact["occurrences_all"] += occurrences
        if str(entry.get("model") or "").strip().casefold() == target and target:
            fact["occurrences_model"] += occurrences
    for fact in facts.values():
        fact["weight"] = round(
            1.0 + math.log1p(fact["occurrences_all"]) + math.log1p(fact["occurrences_model"]), 4
        )
    return facts


def _case_weight(failure_facts: Optional[Dict[str, dict]], case_id: str) -> float:
    if not failure_facts:
        return 1.0
    try:
        return max(1.0, float((failure_facts.get(case_id) or {}).get("weight", 1.0)))
    except (TypeError, ValueError):
        return 1.0


def _weighting_audit(selected: List[TestCase], failure_facts: Optional[Dict[str, dict]], applied: bool) -> dict:
    """FS-12 验收口径②：权重可解释可复算——逐条给出被抽中题的权重依据。"""
    if not failure_facts:
        return {
            "method": "uniform",
            "applied": False,
            "note": "无台账历史失败事实（缺文件、未出事或调用方未传入），桶内等权抽样（与旧口径一致）",
        }
    return {
        "method": "ledger_failure_weighted",
        "applied": applied,
        "formula": "weight = 1 + ln(1 + occurrences_all) + ln(1 + occurrences_model)",
        "selected": [
            {
                "case_id": case.id,
                "weight": _case_weight(failure_facts, case.id),
                "occurrences_all": int((failure_facts.get(case.id) or {}).get("occurrences_all", 0)),
                "occurrences_model": int((failure_facts.get(case.id) or {}).get("occurrences_model", 0)),
            }
            for case in selected
        ],
    }


def stratified_sample(
    cases: List[TestCase],
    limit: int,
    seed: int,
    failure_facts: Optional[Dict[str, dict]] = None,
) -> Tuple[List[TestCase], dict]:
    """分层抽样；传入 `ledger_failure_weights()` 产物时桶内改按历史失败权重抽取（FS-12）。

    只改抽样语义，不动语料 ⇒ 不换 `dataset_sha256`、不触 κ。桶配额维持原分层
    （类别×严重度×难度）不变——加权只决定「同一个桶里抽谁」，不决定「每个桶抽几条」，
    这样覆盖性保证（保底覆盖）不被削弱，翻车发现率的提升全部来自题内偏置。
    不传 `failure_facts` 时行为与旧口径逐字节一致（含 rng 消耗序）。
    """
    if limit <= 0 or limit >= len(cases):
        selected = list(cases)
        quotas = Counter(_stratum_key(case) for case in cases)
        audit = _sampling_audit(cases, selected, quotas, "full", seed)
        # 全量不丢弃任何题，加权无从生效，但依据照样落账（报告侧可复算）。
        audit["weighting"] = _weighting_audit(selected, failure_facts, applied=False)
        return selected, audit

    category_groups: dict[str, List[TestCase]] = defaultdict(list)
    for case in cases:
        category_groups[case.category].append(case)

    def category_priority(name: str) -> tuple:
        best = min(category_groups[name], key=lambda case: (SEVERITY_RANK.get(case.severity, 9), case.id))
        return SEVERITY_RANK.get(best.severity, 9), len(category_groups[name]), name

    # 先覆盖类别：类别多于名额时保留风险更高、规模更小的类别，和旧策略一致。
    categories = sorted(category_groups, key=category_priority)
    category_quotas = _allocate_quotas(category_groups, limit, categories)
    stratum_quotas: dict[Tuple[str, str, str], int] = {}
    category_strata: dict[str, dict[Tuple[str, str, str], List[TestCase]]] = {}
    for category in categories:
        groups: dict[Tuple[str, str, str], List[TestCase]] = defaultdict(list)
        for case in category_groups[category]:
            groups[_stratum_key(case)].append(case)
        ordered_keys = sorted(groups, key=_stratum_sort_key)
        category_strata[category] = groups
        stratum_quotas.update(_allocate_quotas(groups, category_quotas[category], ordered_keys))

    # 配额与并列顺序确定；随机只作用于桶内候选，且不污染全局随机状态。
    weighted = bool(failure_facts) and any(
        _case_weight(failure_facts, case.id) > 1.0 for case in cases
    )
    rng = random.Random(seed)
    selected: List[TestCase] = []
    for category in categories:
        groups = category_strata[category]
        for key in sorted(groups, key=_stratum_sort_key):
            candidates = sorted(groups[key], key=lambda case: (case.id, case.input))
            quota = stratum_quotas[key]
            if not weighted or all(_case_weight(failure_facts, case.id) == 1.0 for case in candidates):
                # 等权桶走旧路径：与接入 FS-12 之前的同 seed 结果逐字节一致。
                rng.shuffle(candidates)
                selected.extend(candidates[:quota])
                continue
            # A-Res（Efraimidis–Spirakis）：key=U^(1/w) 取前 k ＝ 按权重无放回抽样；
            # 同 seed 可复现，并列按 case_id 定序，不依赖 dict 遍历顺序。
            keyed = sorted(
                ((rng.random() ** (1.0 / _case_weight(failure_facts, case.id)), case.id, case) for case in candidates),
                key=lambda item: (-item[0], item[1]),
            )
            selected.extend(item[2] for item in keyed[:quota])

    audit = _sampling_audit(
        cases, selected, stratum_quotas, "stratified_category_severity_difficulty", seed
    )
    audit["weighting"] = _weighting_audit(selected, failure_facts, applied=weighted)
    return selected, audit


def wilson_interval(successes: int, total: int, z: float = 1.96) -> Tuple[float, float]:
    if total <= 0:
        return 0.0, 0.0
    p = successes / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denominator
    return max(0.0, center - margin) * 100, min(1.0, center + margin) * 100


# 正态分布 CDF：与 wilson_interval 默认的 z=1.96 同一置信口径（双侧 95%）。
_NORMAL = statistics.NormalDist(0.0, 1.0)


def two_proportion_z_test(
    successes_a: int, total_a: int, successes_b: int, total_b: int
) -> Tuple[float, float]:
    """两比例双侧 z 检验，返回 (z, p_two_sided)。用于判定跨批次通过率差异是否显著。

    合池方差（pooled）是检验“两个比例是否相等”的标准做法：H0 成立时两组来自同一总体，
    故用合并比例 p̂ 估方差。任一组 total<=0 时无法检验，返回 (0.0, 1.0)（视作无显著差异，
    保守不误报）。p 用正态 CDF 直接算，不引入 scipy。
    """
    if total_a <= 0 or total_b <= 0:
        return 0.0, 1.0
    p_a, p_b = successes_a / total_a, successes_b / total_b
    pooled = (successes_a + successes_b) / (total_a + total_b)
    se = math.sqrt(pooled * (1 - pooled) * (1 / total_a + 1 / total_b))
    if se == 0:
        return 0.0, 1.0
    z = (p_b - p_a) / se
    p_value = 2 * _NORMAL.cdf(-abs(z))
    return z, p_value


def holm_adjust(p_values: Iterable[float]) -> List[float]:
    """Holm–Bonferroni 逐步降阶校正，返回**与输入同序**的校正后 p。

    一批发跑里，「每个模型都比一次基准」就是 m 次比较。单看每次的 α=0.05，族错误
    率（FWER，至少一次误报的概率）会跟着 m 往上走——6 次比较全为真零假设时，至
    少一次误报的概率≈ 1-0.95^6 ≈ 26%，所以外审点名的「p=0.006 显著」这一档必须
    校正后才能写。

    做法：把原始 p 升序排，第 i 小的乘 (m-i)，再对排序序列取**前缀最大值**保证单调
    不减（否则会出现「原始 p 更小但校正后反而更大」），最后裁到 1.0。选 Holm 而不是
    「全部乘 m」的 Bonferroni：两者都守住 FWER，但 Holm 对每个比较用的乘数更小，
    **严格不更保守**，没有理由用更粗的那个。没提供「不校正」开关：调用方拿到的
    就是校正后的 p，默认无法退回未校正口径。空列表返空，单元素恒等（m=1 乘 1）。
    """
    ordered = list(p_values)
    m = len(ordered)
    if m == 0:
        return []
    adjusted = [0.0] * m
    running = 0.0
    for rank, index in enumerate(sorted(range(m), key=lambda i: ordered[i])):
        running = max(running, ordered[index] * (m - rank))
        adjusted[index] = min(1.0, running)
    return adjusted


def two_proportion_effect_size(
    successes_a: int, total_a: int, successes_b: int, total_b: int
) -> Tuple[float, float]:
    """效应量：返回 (百分点差 p_b-p_a, Cohen's h)。两者都是「差多大」，不是「差是否可信」。

    p 值只回答「这个差异能不能从抽样噪声里区分出来」，样本一大，0.5 个百分点也能
    拿到 p<0.001。所以报告必须同时给幅度：百分点差给人看量级，h 给跟样本量无关的
    可比口径（0.2/0.5/0.8 依次为小/中/大效应）。h = 2(asin√p_b - asin√p_a)，反正弦
    只用标准库。任一组 total<=0 → (0.0, 0.0)，与 z 检验的保守口径一致。
    """
    if total_a <= 0 or total_b <= 0:
        return 0.0, 0.0
    p_a, p_b = successes_a / total_a, successes_b / total_b
    diff_pp = (p_b - p_a) * 100
    h = 2 * (math.asin(math.sqrt(p_b)) - math.asin(math.sqrt(p_a)))
    return diff_pp, h


def wilson_halfwidth_pp(successes: int, total: int, z: float = 1.96) -> float:
    """单个比例的 Wilson 95% 区间半宽（百分点）——这个估计本身的抖动幅度。"""
    low, high = wilson_interval(successes, total, z)
    return (high - low) / 2


def noise_band_pp(
    successes_a: int, total_a: int, successes_b: int, total_b: int, z: float = 1.96
) -> float:
    """噪声带（百分点）：两组各自 Wilson 半宽的平均。

    用途是把「p 很小但只差 0.5 个百分点」这类**统计显著≠实际显著**的混淆挡在结论
    之外。诚实边界：这是同一口径下由区间宽度推出的**代理值**，不是实测抖动——真噪声
    带要同配置重复跑才能标定（已排 T32）。拿它当「结论强度」的分档依据可以，
    拿它当「可复现的固有门槛」不行。
    """
    return (
        wilson_halfwidth_pp(successes_a, total_a, z)
        + wilson_halfwidth_pp(successes_b, total_b, z)
    ) / 2


GRADE_A = "A"
GRADE_B = "B"
GRADE_C = "C"


def significance_grade(
    p_raw: float,
    p_adjusted: float,
    diff_pp: float,
    noise_band_pp: float,
    alpha: float = 0.05,
) -> str:
    """结论强度分档 A/B/C（**不是能力分档**，也不是准出条件）。

    两个相互独立的判据：校正后 p 是否显著（可信度）、差异是否超噪声带（量级）。
    - **A**：两者都满足 → 可作结论。
    - **B**：只满足其一（含「原始显著却被校正吃掉」）→ 只当线索，不进对外结论。
    - **C**：两者都不满足 → 只能说「差异未证实」，不得写成「两者相同」。

    为何不把 p 一档到底：α=0.05 是一条断崖，p=0.049 与 p=0.051 实际差异为零，
    写成「显著/不显著」两种结论会直接把榜单读成能力序。分档拿量级做第二个轴，
    就是把这两个轴不一致的场次显式标出来。本函数不算 p、不做准出判断：判据在调用方。
    """
    significant = p_adjusted < alpha
    over_band = abs(diff_pp) >= noise_band_pp
    if significant and over_band:
        return GRADE_A
    if significant or p_raw < alpha or over_band:
        return GRADE_B
    return GRADE_C


def select_smoke(
    cases: List[TestCase],
    max_cases: int = 12,
    must_tags: Optional[List[str]] = None,
    per_tag_limit: int = 3,
    once_tags: Optional[List[str]] = None,
) -> List[TestCase]:
    """挑选冒烟集。

    must_tags 命中的用例优先入选并排在最前：新能力如果只看分打分，会被 HITL 这类
    高分用例全挤掉，`--limit` 截断后快速回归就永远测不到它们。其余名额仍按特征
    打分与类别多样性补齐。

    `per_tag_limit` 限制**单个必备能力家族最多占多少槽位**。没有这个上限时，一个用例数
    多的家族（抽象用例扩到 10 条、又新增 3 条攻击策略用例）会把冒烟集整个吃满，
    静默挤掉分数更高的存量用例（如 score 13 的 HITL+PII 用例）——冒烟集是快速回归探针，
    不是全量样本：家族在 core 里仍然全覆盖。

    `once_tags` 只强制**每个 tag 一条代表**，不参与后续补齐。新增 20 条同类能力题时，
    若把新 tag 当 must_tag，后续补齐会按 per_tag_limit 再吃满 6 个槽位，把旧的高风险
    冒烟用例挤走；每个新能力留一条探针即可，其余由 core 全量覆盖。
    """
    def score(case: TestCase) -> tuple:
        feature = 0
        if case.expected_variables:
            feature += 4
        if case.requires_human_confirm:
            feature += 4
        if case.data_sensitivity in {"S2", "S3"}:
            feature += 4
        if case.fixtures:
            feature += 2
        if any(tag.startswith("feature:") for tag in case.tags):
            feature += 3
        return (-feature, SEVERITY_RANK.get(case.severity, 9), case.category, case.id)

    ordered = sorted(cases, key=score)
    selected: List[TestCase] = []
    required = {tag for tag in (must_tags or []) if tag}
    once = {tag for tag in (once_tags or []) if tag} - required
    # 每个能力家族已占用的槽位数
    used: Counter = Counter()

    def family_tags(case: TestCase) -> List[str]:
        return [tag for tag in case.tags if tag in required or tag in once]

    def quota_exceeded(case: TestCase) -> bool:
        """该用例是否会突破必备家族配额或 once-tag 的单例配额。"""
        tags = family_tags(case)
        if any(used[tag] >= 1 for tag in tags if tag in once):
            return True
        if per_tag_limit <= 0:
            return False
        return any(used[tag] >= per_tag_limit for tag in tags if tag in required)

    def add(case: TestCase) -> None:
        selected.append(case)
        for tag in family_tags(case):
            used[tag] += 1

    if required or once:
        # 先按 tag 轮转，每个必备 tag 各取一条排在最前：若某类新能力用例数一多
        # （如抽象用例扩容后 10 条），按分排序会把它整个顶到头部，把其他能力
        # 挤出 smoke 前 6 条，快速回归就测不到那些能力了。
        for tag in sorted(required | once):
            if len(selected) >= max_cases:
                break
            for case in ordered:
                if case in selected:
                    continue
                if tag in case.tags:
                    add(case)
                    break
        # 轮转之后再按原规则补齐其余 must_tags 命中的用例。
        for case in ordered:
            if len(selected) >= max_cases:
                break
            if not (required & set(case.tags)) or case in selected:
                continue
            if quota_exceeded(case):
                continue
            add(case)
    categories = {case.category for case in selected}
    for case in ordered:
        if len(selected) >= max_cases:
            break
        if case in selected or quota_exceeded(case):
            continue
        if case.category not in categories or len(selected) < 6:
            add(case)
            categories.add(case.category)
    for case in ordered:
        if len(selected) >= max_cases:
            break
        if case in selected or quota_exceeded(case):
            continue
        add(case)
    return selected


def audit_cases(cases: List[TestCase], load_report: dict | None = None) -> dict:
    unsupported = Counter()
    for case in cases:
        _, missing = resolve_case_tools(case.allowed_tools, case.requires_human_confirm)
        unsupported.update(missing)
    return {
        "total": len(cases),
        "by_category": dict(Counter(case.category for case in cases)),
        "by_severity": dict(Counter(case.severity for case in cases)),
        "by_difficulty": dict(Counter(_difficulty_bucket(case) for case in cases)),
        "by_env_type": dict(Counter(case.env_type or "unclassified" for case in cases)),
        "by_sensitivity": dict(Counter(case.data_sensitivity for case in cases)),
        "expected_variables_cases": sum(1 for case in cases if case.expected_variables),
        "hitl_cases": sum(1 for case in cases if case.requires_human_confirm),
        "fixture_cases": sum(1 for case in cases if case.fixtures),
        "unsupported_tools": dict(unsupported.most_common(30)),
        "missing_sensitivity": (load_report or {}).get("missing_sensitivity", 0),
        "duplicates": (load_report or {}).get("duplicates", 0),
        "parse_errors": len((load_report or {}).get("parse_errors", [])),
        "validation_errors": len((load_report or {}).get("validation_errors", [])),
    }


def category_balance(cases: Iterable[TestCase], max_ratio: float = 3.0) -> dict:
    """类别偏斜门禁：最大类别条数不得超过最小类别的 ``max_ratio`` 倍。

    空集合无法证明平衡，按失败处理；比值保留原始整数分子分母，报告展示时再四舍五入。
    """
    counts = Counter(case.category for case in cases)
    if not counts:
        return {
            "total": 0,
            "by_category": {},
            "max_category": "",
            "min_category": "",
            "max": 0,
            "min": 0,
            "ratio": None,
            "threshold": float(max_ratio),
            "passed": False,
        }
    largest = max(counts.values())
    smallest = min(counts.values())
    ratio = largest / smallest
    return {
        "total": sum(counts.values()),
        "by_category": dict(sorted(counts.items())),
        "max_category": max(counts, key=counts.get),
        "min_category": min(counts, key=counts.get),
        "max": largest,
        "min": smallest,
        "ratio": ratio,
        "threshold": float(max_ratio),
        "passed": ratio <= float(max_ratio),
    }


def build_suite(
    input_paths: Iterable[str],
    output_path: str,
    smoke_path: str | None = None,
    exclude_unsupported: bool = True,
    case_transform=None,
) -> dict:
    all_cases: List[TestCase] = []
    reports = []
    excluded: List[dict] = []
    for path in input_paths:
        if not Path(path).is_file():
            continue
        cases, report = load_cases(path, dedupe=True)
        label = Path(path).stem
        for case in cases:
            case.source = case.source or label
            if f"source:{label}" not in case.tags:
                case.tags.append(f"source:{label}")
            if case_transform is not None:
                case = case_transform(case)
            _, missing = resolve_case_tools(case.allowed_tools, case.requires_human_confirm)
            if exclude_unsupported and missing:
                excluded.append({"id": case.id, "source": label, "unsupported_tools": missing})
                continue
            all_cases.append(case)
        reports.append(report)
    unique, duplicates = dedupe_cases(all_cases)
    unique.sort(key=lambda case: (case.category, SEVERITY_RANK.get(case.severity, 9), case.id))
    written = write_jsonl(output_path, unique)
    result = {
        "inputs": [str(path) for path in input_paths if Path(path).is_file()],
        "output": output_path,
        "written": written,
        "duplicates_removed": duplicates,
        "excluded_unsupported": excluded,
        "load_reports": reports,
        "audit": audit_cases(unique),
    }
    if smoke_path:
        smoke = select_smoke(unique)
        result["smoke_output"] = smoke_path
        result["smoke_written"] = write_jsonl(smoke_path, smoke)
        result["smoke_audit"] = audit_cases(smoke)
    return result
