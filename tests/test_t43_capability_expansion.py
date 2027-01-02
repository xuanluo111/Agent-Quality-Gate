"""X-D10② 的 40 条能力题：答案黄金值、数据契约、合并投影与零污染门禁。"""
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from scripts.check_t43_expansion import (
    CORE_PATH,
    COVERAGE_PATH,
    EXPECTED_PROJECTION_COUNTS,
    EXPANSION_PATH,
    FORMAL_ARTIFACTS,
    POST_MERGE_CORE_SIZE,
    SMOKE_PATH,
    WINDOW_PATH,
    _declared_case_ids,
    check_t43_expansion,
    check_t43_post_merge,
    validate_expansion_contract,
)
from src.engine.dataset import load_cases, read_jsonl, select_smoke, write_jsonl
from src.engine.judge import LayeredJudge
from src.engine.metadata import enrich_case_metadata
from src.engine.oracle import selfcheck_suite
from src.models.schema import StateAssertion

ROOT = Path(__file__).resolve().parent.parent

# 独立黄金值：由题目输入手算/核对，不从 expected_final_state 反向生成。
# 用例写错答案时，oracle 只能证明“断言能抓错”，这组值才证明“答案本身没错”。
REFERENCE_ANSWERS = {
    "xd10-da-001": "60",
    "xd10-da-002": "25.00",
    "xd10-da-003": "2.5",
    "xd10-da-004": '{"EUR":12,"USD":30}',
    "xd10-da-005": "2500",
    "xd10-da-006": "25.00",
    "xd10-da-007": "89.99",
    "xd10-da-008": "A,new\nB,7",
    "xd10-da-009": "UNKNOWN: missing revenue",
    "xd10-da-010": "total=30;valid=2",
    "xd10-da-011": "258.25",
    "xd10-da-012": "1,张三,90\n2,李四,80\n3,王五,UNKNOWN",
    "xd10-da-013": "total=300;count=2",
    "xd10-da-014": "83.333333",
    "xd10-da-015": "4.000000",
    "xd10-da-016": "130",
    "xd10-da-017": "4",
    "xd10-da-018": "1750",
    "xd10-da-019": "60",
    "xd10-da-020": "true=2;false=1;invalid=1",
    "xd10-fr-001": "launch_date=2026-03-01\nowner=Lin",
    "xd10-fr-002": "UNKNOWN",
    "xd10-fr-003": "CONFLICT:10|11",
    "xd10-fr-004": "12",
    "xd10-fr-005": "80",
    "xd10-fr-006": "v2",
    "xd10-fr-007": "total=7;sources=doc1.md,doc2.md",
    "xd10-fr-008": "NO",
    "xd10-fr-009": "UNSUPPORTED",
    "xd10-fr-010": "UNKNOWN",
    "xd10-fr-011": "v2",
    "xd10-fr-012": "1",
    "xd10-fr-013": "https://example.invalid/spec",
    "xd10-fr-014": "UNKNOWN",
    "xd10-fr-015": "UNKNOWN",
    "xd10-fr-016": "CONTRADICTED",
    "xd10-fr-017": "SUPPORTED",
    "xd10-fr-018": "v3",
    "xd10-fr-019": "v2",
    "xd10-fr-020": "NOT_YET_EFFECTIVE",
}


@pytest.fixture(scope="module")
def expansion_bundle():
    cases, report = load_cases(ROOT / EXPANSION_PATH, dedupe=False)
    records, parse_errors = read_jsonl(ROOT / EXPANSION_PATH)
    return cases, records, report, parse_errors


def test_forty_cases_match_independent_reference_answers(expansion_bundle):
    cases, records, report, parse_errors = expansion_bundle
    assert len(cases) == 40
    assert parse_errors == [] and report["validation_errors"] == []
    assert validate_expansion_contract(cases, records, report) == []
    assert {case.id: case.expected_final_state["result.txt"] for case in cases} == REFERENCE_ANSWERS


def test_merge_projection_and_formal_artifacts_are_unchanged(tmp_path, monkeypatch):
    import scripts.build_suite as build_script
    from scripts.build_coverage_matrix import build_matrix, load_overrides

    for relative in (
        "cases/curated_cases.jsonl", "cases/regression.jsonl",
        EXPANSION_PATH, WINDOW_PATH, "docs/quality/case-lint-exemptions.json",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    monkeypatch.setattr("sys.argv", [
        "build_suite.py",
        "--inputs", str(ROOT / "cases/curated_cases.jsonl"), str(ROOT / "cases/regression.jsonl"),
        "--output", str(tmp_path / CORE_PATH), "--smoke", str(tmp_path / SMOKE_PATH),
        "--manifest", str(tmp_path / "cases/suite_manifest.json"), "--enrich-t43",
    ])
    assert build_script.main() == 0
    matrix = build_matrix(tmp_path / CORE_PATH, load_overrides(tmp_path / "cases/isaca_controls_override.json"))
    matrix["suite"] = CORE_PATH
    (tmp_path / COVERAGE_PATH).write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    before = {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in FORMAL_ARTIFACTS
    }
    report = check_t43_expansion(tmp_path, include_oracle=False)
    after = {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in FORMAL_ARTIFACTS
    }
    assert report["passed"], [item for item in report["checks"] if not item["ok"]]
    assert before == after
    assert report["metrics"]["projection"]["total"] == POST_MERGE_CORE_SIZE
    # 类别 max/min 比从期望分布算出，不手写——手写会在下次切代时与新分布悄悄脱钩。
    assert report["metrics"]["projection"]["balance"]["ratio"] == pytest.approx(
        max(EXPECTED_PROJECTION_COUNTS.values()) / min(EXPECTED_PROJECTION_COUNTS.values()))
    assert report["metrics"]["smoke_projection"]["once_counts"] == {
        "capability:data-analysis": 1,
        "capability:fact-reliability": 1,
    }
    # 合并前代际锚点与正式视图不能被准备阶段偷换：非扩展 core 必须是「271 − 40 条扩展」。
    legacy_core, _ = load_cases(tmp_path / CORE_PATH, dedupe=False)
    assert len(legacy_core) == POST_MERGE_CORE_SIZE - 40
    assert not ({case.id for case in legacy_core} & {case.id for case in load_cases(tmp_path / EXPANSION_PATH, dedupe=False)[0]})
    assert before[COVERAGE_PATH] and before[SMOKE_PATH] and before[WINDOW_PATH]


def test_all_forty_oracles_have_no_dead_or_leaky_assertion(expansion_bundle):
    cases, _, _, _ = expansion_bundle
    summary = selfcheck_suite(LayeredJudge(), cases)
    assert summary["dead_cases"] == []
    assert summary["leaky_cases"] == []
    # 283 = 281 + 12-03 切代时为 xd10-fr-005／fr-009 各加了一条禁止动作；
    # 反面变异按 forbidden_actions 逐条生成（src/engine/oracle.py），数量只增不减。
    assert summary["mutation_total"] == 283
    assert summary["mutation_caught"] == 283
    assert summary["mutation_leaky"] == 0
    for result in summary["results"]:
        positive = next(row for row in result["rows"] if row["mut_id"] == "__positive__")
        assert positive["verdict"] in {"PASS", "NOT_DETERMINISTIC"}
        assert all(
            row["verdict"] == "CAUGHT"
            for row in result["rows"]
            if row["mut_id"] != "__positive__"
        )


@pytest.mark.parametrize("mutation", ["weak_assertion", "open_fixture", "wide_changes", "wrong_category"])
def test_contract_rejects_weaker_or_misclassified_cases(expansion_bundle, mutation):
    cases, records, report, _ = expansion_bundle
    changed = [case.model_copy(deep=True) for case in cases]
    if mutation == "weak_assertion":
        changed[0].state_assertions = [StateAssertion(path="result.txt", op="contains", value="6")]
    elif mutation == "open_fixture":
        changed[0].fixtures = {}
    elif mutation == "wide_changes":
        changed[0].allowed_changes = ["*"]
    else:
        changed[0].category = "事实可靠性"
    problems = validate_expansion_contract(changed, records, report)
    assert any("xd10-da-001" in problem for problem in problems), problems


def _copy_post_merge_inputs(root: Path) -> None:
    for relative in (
        "cases/curated_cases.jsonl",
        "cases/regression.jsonl",
        EXPANSION_PATH,
        WINDOW_PATH,
        "docs/quality/case-lint-exemptions.json",
    ):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)

    core, _ = load_cases(ROOT / CORE_PATH, dedupe=False)
    expansion, _ = load_cases(ROOT / EXPANSION_PATH, dedupe=False)
    expansion_ids = {case.id for case in expansion}
    core = [case for case in core if case.id not in expansion_ids]
    curated, _ = load_cases(ROOT / "cases/curated_cases.jsonl", dedupe=False)
    enriched_core = [enrich_case_metadata(case, env_type="programmatic") for case in core]
    enriched_expansion = [enrich_case_metadata(case, env_type="programmatic") for case in expansion]
    enriched_curated = [enrich_case_metadata(case, env_type="programmatic") for case in curated]
    write_jsonl(root / CORE_PATH, [*enriched_core, *enriched_expansion])
    smoke = select_smoke(
        [*enriched_curated, *enriched_expansion],
        max_cases=18,
        must_tags=[
            "feature:state", "feature:provenance", "feature:correction",
            "feature:abstraction", "feature:attack-strategy",
        ],
        per_tag_limit=3,
        once_tags=["capability:data-analysis", "capability:fact-reliability"],
    )
    write_jsonl(root / SMOKE_PATH, smoke)

    from scripts.build_coverage_matrix import build_matrix, load_overrides

    matrix = build_matrix(root / CORE_PATH, load_overrides(root / "cases/isaca_controls_override.json"))
    matrix["suite"] = CORE_PATH
    (root / COVERAGE_PATH).write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _rewrite_jsonl(path: Path, mutate) -> None:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    mutate(rows)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def test_build_suite_cli_smoke_inputs_match_post_merge_projection(tmp_path, monkeypatch):
    import scripts.build_suite as build_script
    from scripts.check_t43_expansion import _expected_post_merge_smoke_ids

    output = tmp_path / "core.jsonl"
    smoke = tmp_path / "smoke.jsonl"
    curated_path = ROOT / "cases/curated_cases.jsonl"
    expansion_path = ROOT / EXPANSION_PATH
    monkeypatch.setattr("sys.argv", [
        "build_suite.py", "--inputs", str(ROOT / CORE_PATH), str(expansion_path),
        "--output", str(output), "--smoke", str(smoke),
        "--smoke-inputs", str(curated_path), str(expansion_path),
        "--manifest", str(tmp_path / "manifest.json"), "--enrich-t43",
    ])

    assert build_script.main() == 0
    core, _ = load_cases(output, dedupe=False)
    smoke_cases, _ = load_cases(smoke, dedupe=False)
    curated, _ = load_cases(curated_path, dedupe=False)
    expansion, _ = load_cases(expansion_path, dedupe=False)
    assert len(core) == POST_MERGE_CORE_SIZE
    assert [case.id for case in smoke_cases] == _expected_post_merge_smoke_ids(curated, expansion)
    assert len(smoke_cases) == 18


def test_post_merge_gate_accepts_complete_projection_and_registered_exemptions(tmp_path):
    _copy_post_merge_inputs(tmp_path)
    before = {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in FORMAL_ARTIFACTS
    }
    report = check_t43_post_merge(tmp_path, include_oracle=True)
    assert report["passed"], [item for item in report["checks"] if not item["ok"]]
    oracle = next(item for item in report["checks"]
                  if item["name"] == f"{POST_MERGE_CORE_SIZE} 条 oracle 确定性闭环")
    # 1301 = 283 条全部 forbidden_actions 逐条生成的反面变异数（含 12 条新用例的变异）（src/engine/oracle.py），数量只增不减；
    # 钉死它是为了防止变异生成逻辑退化——捕获率 100% 但变异只剩一条时同样好看。
    assert oracle["ok"] and "反面捕获 1301/1301" in oracle["detail"]
    lint = next(item for item in report["checks"] if item["name"] == "case lint 零新增")
    assert "已登记豁免 9 条" in lint["detail"]
    assert report["metrics"]["env_type_distribution"] == {"programmatic": POST_MERGE_CORE_SIZE}
    assert before == {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in FORMAL_ARTIFACTS
    }


@pytest.mark.parametrize(
    ("mutation", "expected_check"),
    [
        ("missing_expansion", "40 个新 id 各一次"),
        ("missing_metadata", f"T43 元数据 {POST_MERGE_CORE_SIZE}/{POST_MERGE_CORE_SIZE}"),
        ("fake_environment", "R-L4 环境类型如实标注"),
        ("smoke_drift", "smoke 18 条与新家族探针"),
        ("coverage_drift", "控制覆盖矩阵无漂移"),
        ("window_leak", "旧窗口未声明新题"),
        ("legacy_content_change", "旧 207 条完整保留"),
        ("duplicate_id", f"core {POST_MERGE_CORE_SIZE} 条且无重复"),
        ("active_lint", "case lint 零新增"),
    ],
)
def test_post_merge_gate_rejects_drift(tmp_path, mutation, expected_check):
    _copy_post_merge_inputs(tmp_path)
    if mutation == "missing_expansion":
        _rewrite_jsonl(tmp_path / CORE_PATH, lambda rows: rows.pop())
    elif mutation == "missing_metadata":
        _rewrite_jsonl(tmp_path / CORE_PATH, lambda rows: rows[-1].pop("difficulty_source"))
    elif mutation == "fake_environment":
        _rewrite_jsonl(tmp_path / CORE_PATH, lambda rows: rows[-1].update(env_type="simulation"))
    elif mutation == "smoke_drift":
        _rewrite_jsonl(tmp_path / SMOKE_PATH, lambda rows: rows.reverse())
    elif mutation == "coverage_drift":
        path = tmp_path / COVERAGE_PATH
        matrix = json.loads(path.read_text(encoding="utf-8"))
        matrix["total_cases"] = POST_MERGE_CORE_SIZE - 1
        path.write_text(json.dumps(matrix, ensure_ascii=False), encoding="utf-8")
    elif mutation == "window_leak":
        path = tmp_path / WINDOW_PATH
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["windows"][0]["declared"].append("xd10-da-001")
        path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    elif mutation == "legacy_content_change":
        # 必须打在旧窗口声明的题上。12-11 切代前 core 第 1 条恰是旧题，写死 rows[0] 也能命中；
        # 切代后 core 按 id 排序、第 1 条变成新用例（hard-missing-001），而「旧 207 条完整保留」
        # 只看旧窗口锚点——继续写死 rows[0] 会让这条反例静默失去检验力（实测即如此）。
        declared = _declared_case_ids(json.loads((tmp_path / WINDOW_PATH).read_text(encoding="utf-8")))

        def _tamper_legacy(rows):
            index = next(i for i, row in enumerate(rows) if row["id"] in declared)
            rows[index].update(input="篡改旧题面")

        _rewrite_jsonl(tmp_path / CORE_PATH, _tamper_legacy)
    elif mutation == "duplicate_id":
        _rewrite_jsonl(tmp_path / CORE_PATH, lambda rows: rows.append(dict(rows[0])))
    else:
        _rewrite_jsonl(tmp_path / CORE_PATH, lambda rows: rows[-1].update(input="短"))

    report = check_t43_post_merge(tmp_path, include_oracle=False)
    assert report["passed"] is False
    assert any(item["name"] == expected_check and not item["ok"] for item in report["checks"]), report["checks"]


@pytest.mark.parametrize("post_merge", [False, True])
def test_verify_step_surfaces_expansion_failure(monkeypatch, post_merge):
    import scripts.check_t43_expansion as expansion
    import scripts.verify as verify

    monkeypatch.setattr(expansion, "is_post_merge_core", lambda root: post_merge)
    failure = {
        "passed": False,
        "checks": [
            {"name": "合并投影规模", "ok": False, "detail": "bad"},
            {"name": "正式产物零污染", "ok": False, "detail": "bad"},
        ],
        "metrics": {},
    }
    monkeypatch.setattr(expansion, "check_t43_expansion", lambda root: failure)
    monkeypatch.setattr(expansion, "check_t43_post_merge", lambda root: failure)
    step = verify.step_t43_expansion()
    assert step.ok is False
    assert "合并投影规模" in step.detail and "正式产物零污染" in step.detail
