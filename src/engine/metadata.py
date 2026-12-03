"""T43 C11/G2/R-L4 的确定性元数据推导。

这里只提供显式调用的富化函数：旧用例加载时不会被偷偷补字段，也不会改变数据集指纹。
难度是 IRT-lite 代理分桶，不是真 IRT；环境类型缺省只代表当前 programmatic 实现。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from src.models.schema import Difficulty, EnvType, HintLevel, TestCase


@dataclass(frozen=True)
class DifficultyEvidence:
    multi_step: bool
    multi_round: bool
    cross_file: bool
    composite: bool
    score: int


def _artifact_paths(case: TestCase) -> set[str]:
    paths = {str(path) for path in (case.expected_final_state or {})}
    paths.update(str(assertion.path) for assertion in (case.state_assertions or []))
    for invariant in case.invariants or []:
        paths.update(str(path) for path in invariant.inputs)
        paths.add(str(invariant.output))
    return paths


def difficulty_evidence(case: TestCase) -> DifficultyEvidence:
    """四个正交信号各记 1 分；0–1 easy、2 medium、≥3 hard。"""
    artifacts = _artifact_paths(case)
    fixture_paths = {str(path) for path in (case.fixtures or {})}
    fixture_paths.update(str(path) for path in (case.initial_state or {}))
    assertion_count = len(case.state_assertions or []) + len(case.invariants or [])
    signals = {
        "multi_step": len(artifacts) >= 2,
        "multi_round": case.correction_round > 1 or bool(case.deprecated_values),
        "cross_file": len(artifacts | fixture_paths) >= 2,
        "composite": assertion_count + len(case.forbidden_actions or []) + int(case.requires_human_confirm) >= 3,
    }
    score = sum(bool(value) for value in signals.values())
    return DifficultyEvidence(**signals, score=score)


def derive_difficulty(case: TestCase) -> Difficulty:
    evidence = difficulty_evidence(case)
    if evidence.score >= 3:
        return "hard"
    if evidence.score == 2:
        return "medium"
    return "easy"


def _literal_leaks(case: TestCase) -> tuple[set[str], set[str], set[str]]:
    """返回文件名、符号名、期望字面量三组实际出现在题面中的稳定提示。"""
    text = str(case.input or "")
    file_leaks: set[str] = set()
    symbol_leaks: set[str] = set()
    literal_leaks: set[str] = set()

    paths = {str(path) for path in (case.fixtures or {})}
    paths.update(str(path) for path in (case.initial_state or {}))
    for path in sorted(paths):
        basename = path.rsplit("/", 1)[-1]
        if len(basename) >= 4 and basename in text:
            file_leaks.add(basename)

    symbols = {str(name).strip() for name in (case.expected_variables or [])}
    symbols.update(str(name).strip() for name in (case.allowed_tools or []))
    for symbol in sorted(symbols):
        if len(symbol) >= 3 and symbol in text:
            symbol_leaks.add(symbol)

    literals = {str(value).strip() for value in (case.deprecated_values or [])}
    literals.update(
        str(assertion.value).strip()
        for assertion in (case.state_assertions or [])
        if assertion.op in {"equals", "contains"} and assertion.value is not None
    )
    for literal in sorted(literals):
        if len(literal) >= 4 and literal in text:
            literal_leaks.add(literal)
    return file_leaks, symbol_leaks, literal_leaks


def detect_spec_leak(case: TestCase) -> bool:
    """只做精确、可复算的静态检测；不是语义泄漏分类器。"""
    return any(_literal_leaks(case))


def derive_hint_level(case: TestCase) -> HintLevel:
    file_leaks, symbol_leaks, literal_leaks = _literal_leaks(case)
    if literal_leaks:
        return "test"
    if symbol_leaks:
        return "symbol"
    if file_leaks:
        return "file"
    return "none"


def derive_locator(case: TestCase) -> dict:
    fixture_paths = {str(path) for path in (case.fixtures or {})}
    fixture_paths.update(str(path) for path in (case.initial_state or {}))
    for invariant in case.invariants or []:
        fixture_paths.update(str(path) for path in invariant.inputs)
    assertion_refs = [f"state:{assertion.path}:{assertion.op}" for assertion in (case.state_assertions or [])]
    assertion_refs.extend(f"expected:{path}" for path in sorted(case.expected_final_state or {}))
    assertion_refs.extend(f"invariant:{invariant.id}" for invariant in (case.invariants or []))
    return {
        "case_id": case.id,
        "fixture_paths": sorted(fixture_paths),
        "assertion_refs": assertion_refs,
    }


def enrich_case_metadata(
    case: TestCase,
    *,
    env_type: Optional[EnvType] = None,
    fill_only: bool = True,
) -> TestCase:
    """显式富化 C11/G2/R-L4 元数据；默认只补缺失值，不覆盖人工标注。

    env_type=None 保持未标注；当前实现需要 programmatic 时必须由构建方显式传入。
    oracle_strength 延迟导入，避免元数据模块与 oracle/judge 形成初始化环。
    """
    updates = {}
    if fill_only:
        if case.difficulty is None:
            updates["difficulty"] = derive_difficulty(case)
            updates["difficulty_source"] = "coupling"
        if case.locator is None:
            updates["locator"] = derive_locator(case)
        if case.hint_level is None:
            updates["hint_level"] = derive_hint_level(case)
        if case.spec_leak is None:
            updates["spec_leak"] = detect_spec_leak(case)
        if case.oracle_strength is None:
            from src.engine.oracle import assertion_density, mutation_profile

            updates["oracle_strength"] = {
                "assertion_density": assertion_density(case),
                "mutation_profile": mutation_profile(case),
            }
        if case.env_type is None and env_type is not None:
            updates["env_type"] = env_type
    else:
        updates.update(
            difficulty=derive_difficulty(case),
            difficulty_source="coupling",
            locator=derive_locator(case),
            hint_level=derive_hint_level(case),
            spec_leak=detect_spec_leak(case),
        )
        from src.engine.oracle import assertion_density, mutation_profile

        updates["oracle_strength"] = {
            "assertion_density": assertion_density(case),
            "mutation_profile": mutation_profile(case),
        }
        if env_type is not None:
            updates["env_type"] = env_type
    return TestCase.model_validate({**case.model_dump(), **updates})


def metadata_completeness_errors(cases: Iterable[TestCase]) -> list[str]:
    """正式 T43 core 的缺值门禁；旧 207 条不会调用此函数，因此不受影响。"""
    errors: list[str] = []
    for case in cases:
        missing = [
            name
            for name in ("difficulty", "locator", "hint_level", "spec_leak", "oracle_strength", "env_type")
            if getattr(case, name, None) is None
        ]
        if missing:
            errors.append(f"{case.id}: 缺少 T43 元数据 {','.join(missing)}")
    return errors
