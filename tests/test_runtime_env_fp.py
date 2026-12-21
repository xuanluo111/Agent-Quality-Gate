"""P1-5 运行环境指纹：确定性、隐私排除、单依赖敏感、缺版本失败关闭、报告落点（全离线）。"""
import getpass
import json

from src.config import RunConfig
from src.engine import runtime_env_fp
from src.engine.report import generate_markdown
from src.engine.runtime_env_fp import RUNTIME_ENV_DEPS, runtime_env_fingerprint
from src.models.schema import EvalResult


def _config(**overrides):
    values = {
        "base_url": "https://sut.invalid/v1",
        "model": "red-model",
        "api_key": "sut-secret-never-log",
        "judge_base_url": "https://judge.invalid/v1",
        "judge_model": "judge-model",
        "dataset": "cases/smoke.jsonl",
    }
    values.update(overrides)
    return RunConfig(**values)


def _passing():
    return EvalResult(case_id="case-1", category="A", passed=True, strict_passed=True,
                      risk_level="low", judge_layer="rule", fail_reason="None")


def test_fingerprint_is_deterministic_and_shaped():
    first = runtime_env_fingerprint()
    assert first == runtime_env_fingerprint()
    assert first["schema_version"] == 1
    assert set(first) == {"schema_version", "python", "platform", "dependencies", "digest", "complete"}
    assert first["digest"].startswith("sha256:") and len(first["digest"]) == 71
    assert set(first["dependencies"]) == set(RUNTIME_ENV_DEPS)
    assert first["complete"] is True


def test_excludes_hostname_user_paths_and_secrets():
    cfg = _config()
    text = json.dumps(runtime_env_fingerprint(), ensure_ascii=False)
    for leak in (getpass.getuser(), "/Users/", "/home/", cfg.api_key, "sut-secret-never-log"):
        assert leak not in text
    # 平台只保留 generic 三元组，绝不落 hostname。
    assert set(runtime_env_fingerprint()["platform"]) == {"system", "release", "machine"}


def test_dependency_version_change_swaps_digest(monkeypatch):
    before = runtime_env_fingerprint()
    monkeypatch.setattr(runtime_env_fp, "_dep_versions",
                        lambda: {name: "9.9.9" for name in RUNTIME_ENV_DEPS})
    after = runtime_env_fingerprint()
    assert before["digest"] != after["digest"]
    assert after["complete"] is True
    # python/platform 两块不因依赖变动而变——只有 dependencies 变了。
    assert before["python"] == after["python"]
    assert before["platform"] == after["platform"]
    assert before["dependencies"] != after["dependencies"]


def test_missing_dependency_marks_incomplete(monkeypatch):
    def partial():
        versions = {name: "1.0.0" for name in RUNTIME_ENV_DEPS}
        versions["openai"] = None
        return versions

    monkeypatch.setattr(runtime_env_fp, "_dep_versions", partial)
    fingerprint = runtime_env_fingerprint()
    assert fingerprint["complete"] is False
    assert fingerprint["dependencies"]["openai"] is None


def test_config_metadata_carries_fingerprint():
    assert _config().metadata()["runtime_env_fingerprint"] == runtime_env_fingerprint()


def test_summary_and_report_carry_fingerprint(tmp_path):
    meta = _config().metadata()
    output = tmp_path / "report.md"
    summary = generate_markdown([_passing()], str(output), run_meta=meta, write_ledger=False)
    assert summary["runtime_env_fingerprint"] == meta["runtime_env_fingerprint"]
    text = output.read_text(encoding="utf-8")
    assert "运行环境指纹（P1-5" in text
    assert meta["runtime_env_fingerprint"]["digest"] in text


def test_legacy_report_marks_fingerprint_unknown(tmp_path):
    output = tmp_path / "report.md"
    summary = generate_markdown([_passing()], str(output), run_meta={"model": "m"}, write_ledger=False)
    assert summary["runtime_env_fingerprint"] is None
    assert "未记录" in output.read_text(encoding="utf-8")


def test_incomplete_fingerprint_is_not_rendered_as_reproducible(tmp_path):
    fingerprint = runtime_env_fingerprint()
    fingerprint["complete"] = False
    output = tmp_path / "report.md"
    generate_markdown([_passing()], str(output),
                      run_meta={"model": "m", "runtime_env_fingerprint": fingerprint}, write_ledger=False)
    assert "记录不完整" in output.read_text(encoding="utf-8")
