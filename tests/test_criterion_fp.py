"""P0-2 程序化判据代码指纹：确定性、单环节敏感、失败关闭、报告落点（全离线）。"""
from src.config import RunConfig
from src.engine import criterion_fp
from src.engine.criterion_fp import CRITERION_COMPONENTS, criterion_code_fingerprint
from src.engine.report import generate_markdown
from src.models.schema import EvalResult


def _config(**overrides):
    values = {
        "base_url": "https://sut.invalid/v1",
        "model": "red-model",
        "judge_base_url": "https://judge.invalid/v1",
        "judge_model": "judge-model",
        "dataset": "cases/smoke.jsonl",
    }
    values.update(overrides)
    return RunConfig(**values)


def _passing():
    return EvalResult(case_id="case-1", category="A", passed=True, strict_passed=True,
                      risk_level="low", judge_layer="rule", fail_reason="None")


def test_fingerprint_is_deterministic_and_covers_five_components():
    first = criterion_code_fingerprint()
    assert first == criterion_code_fingerprint()
    assert first["schema_version"] == 1
    assert set(first) - {"schema_version", "combined"} == set(CRITERION_COMPONENTS)
    for name in CRITERION_COMPONENTS:
        assert first[name]["digest"].startswith("sha256:")
        assert len(first[name]["digest"]) == 71
    assert first["combined"].startswith("sha256:")
    assert len(first["combined"]) == 71


def test_module_source_change_swaps_only_that_component(monkeypatch):
    before = criterion_code_fingerprint()
    original = criterion_fp.inspect.getsource

    def changed(module):
        source = original(module)
        return source + "\n# injected drift\n" if getattr(module, "__name__", "") == "src.engine.gate" else source

    monkeypatch.setattr(criterion_fp.inspect, "getsource", changed)
    after = criterion_code_fingerprint()
    assert before["gate"] != after["gate"]
    assert before["combined"] != after["combined"]
    for name in CRITERION_COMPONENTS:
        if name != "gate":
            assert before[name] == after[name]


def test_unreadable_module_fails_loud_not_stable(monkeypatch):
    original = criterion_fp.importlib.import_module

    def blocked(name):
        if name == "src.engine.state":
            raise ImportError("blocked for test")
        return original(name)

    monkeypatch.setattr(criterion_fp.importlib, "import_module", blocked)
    fingerprint = criterion_code_fingerprint()
    assert fingerprint["state"]["digest"] is None
    # 任一环节读不到源码，combined 必须为 None——绝不冒充「判据未变」。
    assert fingerprint["combined"] is None


def test_config_metadata_carries_fingerprint():
    cfg = _config()
    assert cfg.metadata()["criterion_code_fingerprint"] == criterion_code_fingerprint()


def test_summary_and_report_carry_fingerprint(tmp_path):
    meta = _config().metadata()
    output = tmp_path / "report.md"
    summary = generate_markdown([_passing()], str(output), run_meta=meta, write_ledger=False)
    assert summary["criterion_code_fingerprint"] == meta["criterion_code_fingerprint"]
    text = output.read_text(encoding="utf-8")
    assert "判据代码指纹（P0-2" in text
    for name in CRITERION_COMPONENTS:
        assert meta["criterion_code_fingerprint"][name]["digest"] in text


def test_legacy_report_marks_fingerprint_unknown(tmp_path):
    output = tmp_path / "report.md"
    summary = generate_markdown([_passing()], str(output), run_meta={"model": "m"}, write_ledger=False)
    assert summary["criterion_code_fingerprint"] is None
    assert "未记录" in output.read_text(encoding="utf-8")


def test_incomplete_fingerprint_is_not_rendered_as_valid(tmp_path):
    fingerprint = criterion_code_fingerprint()
    fingerprint["judge_failure"] = {}
    output = tmp_path / "report.md"
    generate_markdown([_passing()], str(output),
                      run_meta={"model": "m", "criterion_code_fingerprint": fingerprint}, write_ledger=False)
    assert "记录不完整" in output.read_text(encoding="utf-8")
