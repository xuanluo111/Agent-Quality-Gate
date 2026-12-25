"""C10 供应链锁定校验（check_supply_chain）单测。

这里锁的是「框架侧依赖是否真被钉死」，全离线、不联网：喂文本进去，出来结构化报告。
最后一组还直接对仓库里真实的 requirements.txt / requirements.lock 做一次集成断言，
防止单测用假数据全绿、真实文件却是脏的。
"""
from pathlib import Path

from check_supply_chain import (
    _release_tuple,
    check,
    main,
    normalize,
    parse_lock_entries,
    parse_requirements,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_normalize_pep503():
    # 大小写不敏感，`_`/`.`/连续分隔符归一为单个 `-`；但绝不会无中生有地插入分隔符。
    assert normalize("PYTHON_DOTENV") == normalize("python-dotenv") == "python-dotenv"
    assert normalize("pydantic_core") == "pydantic-core"
    assert normalize("Foo.Bar") == "foo-bar"


def test_release_tuple_compares_numeric_prefix():
    assert _release_tuple("2.9.0.post0") == (2, 9, 0)
    assert _release_tuple("1.30.0") < _release_tuple("1.31")
    assert _release_tuple("3.29.0") > _release_tuple("1.30.0")


def test_parse_requirements_skips_comments_and_option_lines():
    text = "# comment\n-r requirements.txt\n\nopenai>=1.30.0\npydantic>=2.0.0  # via x\n"
    entries = parse_requirements(text)
    names = {norm for norm, _orig, _lower in entries}
    assert names == {"openai", "pydantic"}


def test_parse_lock_flags_non_pinned_lines():
    text = "openai==2.0.0\npydantic>=2.0.0\nmatplotlib\n"
    pinned, unpinned = parse_lock_entries(text)
    assert pinned == {"openai": "2.0.0"}
    assert set(unpinned) == {"pydantic>=2.0.0", "matplotlib"}


def test_check_ok_when_every_direct_dep_pinned_at_or_above_bound():
    req = "openai>=1.30.0\npython-dotenv>=1.0.0\n"
    lock = "openai==2.0.0\npython-dotenv==1.2.4\nanyio==4.15.1\n"
    report = check(req, lock)
    assert report["ok"] is True
    assert report["missing_from_lock"] == []
    assert report["unpinned_lines"] == []
    assert report["bound_violations"] == []


def test_check_reports_missing_direct_dep():
    req = "openai>=1.30.0\nrequests>=2.0.0\n"
    lock = "openai==2.0.0\n"
    report = check(req, lock)
    assert report["ok"] is False
    assert report["missing_from_lock"] == ["requests"]


def test_check_reports_lock_below_declared_bound():
    req = "openai>=2.0.0\n"
    lock = "openai==1.5.0\n"
    report = check(req, lock)
    assert report["ok"] is False
    assert report["bound_violations"][0]["package"] == "openai"
    assert report["bound_violations"][0]["locked"] == "1.5.0"


def test_check_rejects_unpinned_lock_line():
    req = "openai>=1.0.0\n"
    lock = "openai>=1.30.0\n"
    report = check(req, lock)
    assert report["ok"] is False
    assert "openai>=1.30.0" in report["unpinned_lines"]


def test_main_exit_codes(tmp_path):
    req = tmp_path / "requirements.txt"
    lock = tmp_path / "requirements.lock"
    req.write_text("openai>=1.30.0\n", encoding="utf-8")
    lock.write_text("openai==2.0.0\n", encoding="utf-8")
    assert main(["--requirements", str(req), "--lock", str(lock)]) == 0
    lock.write_text("openai==1.0.0\n", encoding="utf-8")  # 低于下界
    assert main(["--requirements", str(req), "--lock", str(lock)]) == 1
    assert main(["--requirements", str(req), "--lock", str(tmp_path / "missing.lock")]) == 1


def test_real_repo_lock_is_consistent():
    """真实文件必须过校验：单测假数据全绿不代表仓库自身干净。"""
    req = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    lock = (REPO_ROOT / "requirements.lock").read_text(encoding="utf-8")
    report = check(req, lock)
    assert report["ok"] is True, report


# ---------- CI 里的 pip-audit 牙齿（12-10 A3：只在 PR 触碰依赖清单时阻断） ----------
#
# 为什么用文本断言而不是 yaml.safe_load：PyYAML 不在本仓四个依赖声明文件里（本机
# `.venv` 里那份是传递依赖），拿它写进测试就会「本机绿、克隆 ImportError」。本检面只
# 关心三件事——谁带 continue-on-error、谁的 if 绑到哪个输出、检测步是否真拿得到基线，
# 用缩进切块足够；键名层级合法性另有 `verify.py` 的 workflow 白名单项负责。

CI_FILE = REPO_ROOT / ".github" / "workflows" / "aqg-ci.yml"


def _supply_chain_steps() -> list:
    """把 supply-chain job 的 steps 按缩进切成文本块（每块一个 step）。"""
    import re

    lines = CI_FILE.read_text(encoding="utf-8").splitlines()
    start = lines.index("  supply-chain:")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if re.match(r"^  \S", lines[index]):
            end = index
            break
    steps, current = [], None
    for raw in lines[start:end]:
        if re.match(r"^      - ", raw):
            current = [raw]
            steps.append(current)
        elif current is not None:
            current.append(raw)
    return ["\n".join(step) for step in steps]


def _step_named(fragment: str) -> str:
    matches = [step for step in _supply_chain_steps() if fragment in step]
    assert len(matches) == 1, f"期望恰好一个含 {fragment!r} 的 step，实得 {len(matches)}"
    return matches[0]


def test_ci_pip_audit_blocking_step_has_no_continue_on_error():
    """有牙的那一步必须真能拦：带上 continue-on-error 就等于「看起来跑了其实不拦」。"""
    step = _step_named("blocking: manifests changed")

    assert "continue-on-error" not in step, step
    assert "pip-audit -r requirements.lock" in step, step
    assert "steps.deps.outputs.changed == 'true'" in step, step


def test_ci_pip_audit_advisory_step_keeps_mirror_condition():
    """没触碰时仍是咨询级，且条件必须与阻断步互斥——否则会同时跑或都不跑。"""
    step = _step_named("advisory: manifests untouched")

    assert "continue-on-error: true" in step, step
    assert "steps.deps.outputs.changed != 'true'" in step, step


def test_ci_dependency_change_detection_feeds_the_gate():
    """检测步必须真的把布尔量写进 GITHUB_OUTPUT，并且拿得到 PR 基线。

    `fetch-depth: 0` 是这里最容易静默失效的一环：actions/checkout 默认只给一个 commit，
    `git diff <base> HEAD` 会直接失败，那时两条审计步的 if 永远走 advisory —— 牙齿掉光
    而流水线全绿。
    """
    detection = _step_named("Detect dependency-manifest changes")
    checkout = _supply_chain_steps()[0]

    assert "id: deps" in detection, detection
    assert "github.event_name == 'pull_request'" in detection, detection
    assert 'changed=true" >> "$GITHUB_OUTPUT"' in detection, detection
    assert 'changed=false" >> "$GITHUB_OUTPUT"' in detection, detection
    assert "requirements*" in detection and "pyproject.toml" in detection, detection
    assert "fetch-depth: 0" in checkout, checkout


def test_ci_step_names_with_bare_inner_colon_are_rejected():
    """step 名里出现未加引号的 `: `，YAML 会判整份文件语法错 → Actions 拒解、一个 job 都不跑。

    12-10 实施 A3 时真写出来过（`- name: Audit pinned dependencies (blocking: manifests changed)`），
    靠一次性 yaml 探针才发现。本例把这条坑钉成常驻断言：值必须以引号包裹才允许含 `: `。
    """
    offenders = []
    for raw in CI_FILE.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped.startswith("- name:"):
            continue
        value = stripped[len("- name:") :].strip()
        if value[:1] in {'"', "'"}:
            continue
        if ": " in value:
            offenders.append(raw)

    assert offenders == [], offenders


def test_ci_push_trigger_surface_covers_the_authoring_branch():
    """12-10 拍板：hzg 必须在 push 触发面里；12-25 追加第 4 条线 feat/isaca-control-coverage。

    此前只列 main／dev，两次推 hzg 实测零 run（`gh run list` 按 headSha 查不到）。这类
    回退最阴：CI 没跑不等于 CI 失败，流水线上一片绿而那次提交根本没被检过。本例同时
    拒绝「触发面写法被改动却没来看我」——正则取不到就明确报错，不当成通过。

    12-25 扩面（方向**变严**，不是放宽）：该线曾是 11-30 至 12-08 的主力工作分支（PR
    #2–#6 均从它开出），直接推它而不开 PR 时 push 事件零 run。断言仍取**精确相等**而非
    「包含 hzg 即可」，守护强度不变——触发面再变仍须有人来看。
    """
    import re

    match = re.search(r"^  push:\n    branches: \[([^\]]*)\]", CI_FILE.read_text(encoding="utf-8"), re.M)
    assert match, "找不到 on.push.branches：触发面形态变了，请同步更新本例而不是让它静默放行"

    branches = [item.strip() for item in match.group(1).split(",") if item.strip()]
    assert branches == ["main", "dev", "hzg", "feat/isaca-control-coverage"], branches
