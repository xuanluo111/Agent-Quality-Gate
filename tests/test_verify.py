"""自检脚本的体检规则单测：规则失效会让 verify 变成“永远通过”，比没有更危险。"""
from pathlib import Path
from types import SimpleNamespace

from scripts.verify import (
    BILINGUAL_FACT_PAIRS,
    COUNT_CLAIM_ANCHORS,
    REQUIRED_CAPABILITY_TAGS,
    REQUIRED_SECTIONS,
    REQUIRED_SUMMARY_KEYS,
    find_bilingual_fact_drift,
    missing_capability_tags,
    missing_report_sections,
    missing_summary_fields,
    parse_collected_count,
    parse_declared_count,
)


def test_missing_summary_fields_lists_only_absent_keys():
    summary = {key: 0 for key in REQUIRED_SUMMARY_KEYS if key != "gate"}
    assert missing_summary_fields(summary) == ["gate"]
    assert missing_summary_fields({key: 0 for key in REQUIRED_SUMMARY_KEYS}) == []


def test_missing_report_sections_detects_chapter_regression():
    """章节标题是 visualize_reports.parse_report 的解析契约，改标题必须能被发现。"""
    full = "\n".join(REQUIRED_SECTIONS)
    assert missing_report_sections(full) == []

    broken = full.replace("## 三、故障事件聚合", "## 三、故障事件")
    assert missing_report_sections(broken) == ["## 三、故障事件聚合"]


def test_missing_capability_tags_lists_absent_tags():
    # 不写死个数：缺哪个报哪个，补齐后为空。
    present = list(REQUIRED_CAPABILITY_TAGS[:-1])
    assert missing_capability_tags(present) == [REQUIRED_CAPABILITY_TAGS[-1]]
    assert missing_capability_tags(set(REQUIRED_CAPABILITY_TAGS)) == []


def test_capability_dataset_covers_all_required_tags():
    """真机层跑的就是这份集合：如果筛漏了能力 tag，“验六项能力”就名不副实。"""
    from scripts.verify import _capability_cases

    picked = _capability_cases(0)
    tags = {tag for case in picked for tag in case.tags}
    assert missing_capability_tags(tags) == []
    assert len(picked) >= 3


def test_capability_dataset_respects_limit():
    from scripts.verify import _capability_cases

    assert len(_capability_cases(2)) == 2
    assert _capability_cases(0) == _capability_cases(999)


def test_step_dataset_keeps_manifest_timestamp_when_content_unchanged(tmp_path, monkeypatch):
    """自检只做校验：数据集内容没变时，不能把 manifest 的 generated_at 改掉。

    否则每跑一次 `make verify` 就会多一个只差时间戳的 diff，把工作区弄脏。
    """
    import json
    from types import SimpleNamespace

    import scripts.verify as verify

    cases = tmp_path / "cases"
    cases.mkdir()
    tags = list(REQUIRED_CAPABILITY_TAGS)
    (cases / "curated_cases.jsonl").write_text('{"id": "a"}\n', encoding="utf-8")
    (cases / "core_suite.jsonl").write_text(
        json.dumps({"id": "a", "tags": tags}) + "\n", encoding="utf-8"
    )
    (cases / "smoke.jsonl").write_text(json.dumps({"id": "a", "tags": tags}) + "\n", encoding="utf-8")
    manifest = cases / "suite_manifest.json"
    manifest.write_text(
        json.dumps({"generated_at": "2026-01-01 00:00:00", "core": {"written": 1}, "smoke": {"written": 1}}),
        encoding="utf-8",
    )
    original = manifest.read_bytes()

    def fake_run(args, timeout=1800):
        # 模拟 build_suite：用例内容不变，只刷新 generated_at
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["generated_at"] = "2026-01-02 00:00:00"
        manifest.write_text(json.dumps(data), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(verify, "_run", fake_run)

    step = verify.step_dataset()

    assert step.ok is True, step.detail
    assert manifest.read_bytes() == original


def test_step_dataset_fails_when_a_suite_keeps_duplicate_ids(tmp_path, monkeypatch):
    """去重没生效时自检必须报错：否则 `--suite regression` 会默默把同一条用例再评一遍。"""
    import json
    from types import SimpleNamespace

    import scripts.verify as verify

    cases = tmp_path / "cases"
    cases.mkdir()
    tags = list(REQUIRED_CAPABILITY_TAGS)
    duplicate = json.dumps({"id": "a", "tags": tags}) + "\n"
    (cases / "curated_cases.jsonl").write_text('{"id": "a"}\n', encoding="utf-8")
    (cases / "core_suite.jsonl").write_text(duplicate * 2, encoding="utf-8")
    (cases / "smoke.jsonl").write_text(duplicate, encoding="utf-8")
    (cases / "suite_manifest.json").write_text(
        json.dumps({"generated_at": "2026-01-01 00:00:00", "core": {"written": 2}, "smoke": {"written": 1}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(verify, "_run", lambda args, timeout=1800: SimpleNamespace(returncode=0, stdout="", stderr=""))

    step = verify.step_dataset()

    assert step.ok is False
    assert "core_suite.jsonl" in step.detail and "重复 id" in step.detail


# ---------------------------------------------------------------------------
# T15：「README 声明条数 == collect 实测条数」自检
# 这条规则本身如果解析错（把日期当条数、锚点丢了退化成假绿），比没有这条规则更糟。
# ---------------------------------------------------------------------------
def _write_readmes(tmp_path, cn_count, en_count):
    """造两份只含锚点与条数的假 README，键名与 `COUNT_CLAIM_ANCHORS` 对齐。"""
    anchors = dict(COUNT_CLAIM_ANCHORS)
    for name, anchor in anchors.items():
        count = cn_count if name.endswith("README.md") else en_count
        (tmp_path / name).write_text(
            f"> **{anchor}**：**{count} 条（collect 口径，实测 2026-11-20）**\n", encoding="utf-8"
        )
    return anchors


def _patch_count_step(monkeypatch, verify, tmp_path, collected):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(
        verify,
        "_run",
        lambda args, timeout=1800: SimpleNamespace(
            returncode=0, stdout=f"{collected} tests collected in 1.23s\n", stderr=""
        ),
    )


def test_declared_count_matches_the_real_readmes():
    """真仓两份 README 都必须锁得到条数，且中英给出同一个数。"""
    from pathlib import Path

    import scripts.verify as verify

    values = {}
    for name, anchor in verify.COUNT_CLAIM_ANCHORS.items():
        text = (Path(verify.ROOT) / name).read_text(encoding="utf-8")
        values[name] = parse_declared_count(text, anchor)
        assert values[name] is not None, f"{name} 的锚点文案被改动了"
    assert len(set(values.values())) == 1


def test_parse_declared_count_skips_dates_and_picks_the_count():
    """日期（2026-11-20）不能被当成条数——锚点丢了时必须返回 None，而不是退化成年份。"""
    anchor = "全仓唯一一处单测条数声明"
    assert parse_declared_count(f"{anchor}：**673 条（实测 2026-11-20）**", anchor) == 673
    # 只有日期、条数被删：宁可 None（自检判红），不要 2026（假绿）。
    assert parse_declared_count(f"{anchor}：实测 2026-11-20", anchor) is None
    # 锚点整段被换掉：同样 None。
    assert parse_declared_count("别的文案：**673 条**", anchor) is None


def test_parse_collected_count_from_pytest_output():
    assert parse_collected_count("673 tests collected in 1.23s") == 673
    assert parse_collected_count("1 test collected in 0.01s") == 1
    assert parse_collected_count("no summary line here") is None
    assert parse_collected_count("") is None
    assert parse_collected_count(None) is None


def test_step_test_count_claim_green_when_declared_equals_collected(tmp_path, monkeypatch):
    import scripts.verify as verify

    _write_readmes(tmp_path, 681, 681)
    _patch_count_step(monkeypatch, verify, tmp_path, 681)

    step = verify.step_test_count_claim()

    assert step.ok is True, step.detail
    assert "681" in step.detail


def test_step_test_count_claim_red_when_declared_count_drifts(tmp_path, monkeypatch):
    """原验收的机器化：新增用例后忘了改声明（或把声明改成假值），自检必须红。"""
    import scripts.verify as verify

    _write_readmes(tmp_path, 673, 673)
    _patch_count_step(monkeypatch, verify, tmp_path, 681)

    step = verify.step_test_count_claim()

    assert step.ok is False
    assert "673" in step.detail and "681" in step.detail


def test_step_test_count_claim_red_when_readmes_disagree(tmp_path, monkeypatch):
    """中英两份必须同数：只改一份是历史上最常见的漏改。"""
    import scripts.verify as verify

    _write_readmes(tmp_path, 681, 673)
    _patch_count_step(monkeypatch, verify, tmp_path, 681)

    step = verify.step_test_count_claim()

    assert step.ok is False
    assert "不一致" in step.detail


def test_step_test_count_claim_red_when_anchor_or_readme_missing(tmp_path, monkeypatch):
    """锚点文案被改坏 / README 被删，都必须判红而不是跳过。"""
    import scripts.verify as verify

    _write_readmes(tmp_path, 681, 681)
    _patch_count_step(monkeypatch, verify, tmp_path, 681)
    readme = tmp_path / "README.md"
    readme.write_text("锚点文案被换掉了：**681 条**\n", encoding="utf-8")

    assert verify.step_test_count_claim().ok is False

    readme.unlink()
    step = verify.step_test_count_claim()
    assert step.ok is False
    assert "缺少 README.md" in step.detail


def test_step_test_count_claim_red_when_collect_output_unparsable(tmp_path, monkeypatch):
    """collect 输出解析不出来（pytest 挂了/口径变了）不能当成通过。"""
    import scripts.verify as verify

    _write_readmes(tmp_path, 681, 681)
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(
        verify,
        "_run",
        lambda args, timeout=1800: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )

    step = verify.step_test_count_claim()

    assert step.ok is False
    assert "collect" in step.detail


# ---------------------------------------------------------------------------
# T48：README 中英事实一致性。词表自身腐烂（两边同时缺）也必须红。
# ---------------------------------------------------------------------------
def _write_bilingual_readmes(tmp_path, pairs=BILINGUAL_FACT_PAIRS):
    (tmp_path / "README.md").write_text("\n".join(cn for cn, _ in pairs) + "\n", encoding="utf-8")
    (tmp_path / "README.en.md").write_text("\n".join(en for _, en in pairs) + "\n", encoding="utf-8")


def test_registered_bilingual_facts_exist_in_real_readmes():
    """真仓基线：词表里每一条都必须在两份 README 同时找得到。"""
    from pathlib import Path

    import scripts.verify as verify

    cn = (Path(verify.ROOT) / "README.md").read_text(encoding="utf-8")
    en = (Path(verify.ROOT) / "README.en.md").read_text(encoding="utf-8")
    assert find_bilingual_fact_drift(cn, en) == []


def test_bilingual_fact_drift_detects_cn_only():
    issues = find_bilingual_fact_drift("中文事实", "", pairs=(("中文事实", "English fact"),))
    assert issues == [
        {
            "cn": "中文事实",
            "en": "English fact",
            "cn_present": True,
            "en_present": False,
            "kind": "one_sided",
        }
    ]


def test_bilingual_fact_drift_detects_en_only():
    issues = find_bilingual_fact_drift("", "English fact", pairs=(("中文事实", "English fact"),))
    assert issues[0]["kind"] == "one_sided"
    assert issues[0]["cn_present"] is False and issues[0]["en_present"] is True


def test_bilingual_fact_drift_red_when_registered_pair_is_missing_from_both():
    """两边一起删也会红：否则词表烂掉后这条门禁会假绿。"""
    issues = find_bilingual_fact_drift("none", "none", pairs=(("中文事实", "English fact"),))
    assert issues[0]["kind"] == "missing_both"
    assert issues[0]["cn_present"] is False and issues[0]["en_present"] is False


def test_step_bilingual_fact_parity_green_when_all_pairs_exist(tmp_path, monkeypatch):
    import scripts.verify as verify

    _write_bilingual_readmes(tmp_path)
    monkeypatch.setattr(verify, "ROOT", tmp_path)

    step = verify.step_bilingual_fact_parity()

    assert step.ok is True, step.detail
    assert f"{len(BILINGUAL_FACT_PAIRS)} 组" in step.detail


def test_step_bilingual_fact_parity_red_when_one_side_drifts(tmp_path, monkeypatch):
    import scripts.verify as verify

    _write_bilingual_readmes(tmp_path)
    en_path = tmp_path / "README.en.md"
    en_path.write_text(en_path.read_text(encoding="utf-8").replace(BILINGUAL_FACT_PAIRS[0][1], "removed"), encoding="utf-8")
    monkeypatch.setattr(verify, "ROOT", tmp_path)

    step = verify.step_bilingual_fact_parity()

    assert step.ok is False
    assert "EN 单侧缺失" in step.detail and BILINGUAL_FACT_PAIRS[0][1] in step.detail


def test_step_bilingual_fact_parity_red_when_readme_missing(tmp_path, monkeypatch):
    import scripts.verify as verify

    _write_bilingual_readmes(tmp_path)
    (tmp_path / "README.en.md").unlink()
    monkeypatch.setattr(verify, "ROOT", tmp_path)

    step = verify.step_bilingual_fact_parity()

    assert step.ok is False
    assert "缺少 README.en.md" in step.detail


def test_step_bilingual_fact_parity_is_registered_in_offline_layer():
    """写出来但没进 main() 的 steps，等于一条永远不跑的自检。"""
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_bilingual_fact_parity()" in block


# ---- 入库件本机身份扫描（T19 的验收式变成自检项）------------------------------
def _fake_identity(monkeypatch, user, home):
    import scripts.verify as verify

    monkeypatch.setattr(verify, "current_identity_env", lambda: (user, home))
    return verify


def _fake_grep(monkeypatch, results):
    """按 token 返回预设 (returncode, stdout)；未列出的 token 视为无命中。"""
    import scripts.verify as verify

    calls = []

    def fake_run(args, timeout=1800):
        token = args[-1]
        calls.append(args)
        code, out = results.get(token, (1, ""))
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    monkeypatch.setattr(verify, "_run", fake_run)
    return calls


def test_identity_tokens_collects_personal_user_and_home():
    from scripts.verify import identity_tokens

    assert identity_tokens("zhangsan", "/Users/zhangsan") == {"zhangsan", "/Users/zhangsan"}


def test_identity_tokens_skips_generic_accounts():
    """CI 账户与 root 不收：扫它们只会到处误报，误报三次就等于废掉这条自检。"""
    from scripts.verify import identity_tokens

    assert identity_tokens("runner", "/home/runner") == set()
    assert identity_tokens("root", "/root") == set()


def test_identity_tokens_requires_length_but_home_tail_is_checked_on_its_own():
    """用户名太短（bob）不扫——它会在无关文本里误命中；但家目录尾段够长就单独收。"""
    from scripts.verify import identity_tokens

    assert identity_tokens("bob", "/Users/bob") == set()
    assert identity_tokens("bob", "/Users/bobby") == {"/Users/bobby"}


def test_parse_grep_hits_dedupes_and_ignores_noise():
    from scripts.verify import parse_grep_hits

    out = "docs/a.md:3:x\nsrc/b.py:12:y\nsrc/b.py:12:z\nBinary file README.md matches\nbad line\n"
    assert parse_grep_hits(out) == ["docs/a.md:3", "src/b.py:12"]
    assert parse_grep_hits("") == []
    assert parse_grep_hits(None) == []


def test_step_local_identity_hygiene_green_when_no_hits(monkeypatch):
    verify = _fake_identity(monkeypatch, "zhangsan", "/Users/zhangsan")
    _fake_grep(monkeypatch, {})

    step = verify.step_local_identity_hygiene()

    assert step.ok is True, step.detail
    assert "0 命中" in step.detail


def test_step_local_identity_hygiene_red_lists_offending_files(monkeypatch):
    verify = _fake_identity(monkeypatch, "zhangsan", "/Users/zhangsan")
    _fake_grep(
        monkeypatch,
        {
            "zhangsan": (0, "tests/test_x.py:5:/Users/zhangsan/tmp\n"),
            "/Users/zhangsan": (0, "tests/test_x.py:5:/Users/zhangsan/tmp\ndocs/y.md:9:/Users/zhangsan\n"),
        },
    )

    step = verify.step_local_identity_hygiene()

    assert step.ok is False
    # 同一行被两个 token 各命中一次，只能算一处：2 处命中 / 2 个文件
    assert "2 处命中 / 2 个文件" in step.detail
    assert "tests/test_x.py" in step.detail and "docs/y.md" in step.detail


def test_step_local_identity_hygiene_red_when_git_grep_cannot_run(monkeypatch):
    """扫描没跑成（rc 非 0/1）不得当成干净——假绿比红更糟。"""
    verify = _fake_identity(monkeypatch, "zhangsan", "/Users/zhangsan")
    _fake_grep(monkeypatch, {"zhangsan": (128, "")})

    step = verify.step_local_identity_hygiene()

    assert step.ok is False
    assert "git grep 执行失败" in step.detail


def test_step_local_identity_hygiene_skip_is_stated_not_silent(monkeypatch):
    """通用账户下判 OK，但必须把「跳过」写在输出里，不能伪装成“已扫过且干净”。"""
    verify = _fake_identity(monkeypatch, "runner", "/home/runner")
    calls = _fake_grep(monkeypatch, {})

    step = verify.step_local_identity_hygiene()

    assert step.ok is True
    assert "跳过" in step.detail
    assert calls == []


def test_step_local_identity_hygiene_is_registered_in_offline_layer():
    """写出来但没进 main() 的 steps，等于一条永远不跑的自检。"""
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_local_identity_hygiene()" in block


def test_the_repo_itself_passes_the_identity_gate():
    """真仓实测：本机跑要求 0 命中；CI 的通用账户下要求明写跳过。两种都不许红。

    前提是本目录在 git 工作树内：`git archive` 导出的源码包没有 `.git`，`git grep`
    会以 rc=128 失败，而那一分支已被 `test_..._red_when_git_grep_cannot_run` 刻意钉成红
    （扫描没跑成不算干净）。此时本断言的对照面不存在，按环境前置 skip，而不是回头放宽产品代码。
    """
    import subprocess

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip(
            "不在 git 工作树内（源码包/归档形态）：无法界定「已跟踪文件」集合，身份自检不适用"
        )

    step = verify.step_local_identity_hygiene()

    assert step.ok is True, step.detail


# ---------------------------------------------------------------- 构建口径一致
def test_logical_build_commands_merges_backslash_continuation():
    """续行必须拼成一条命令：否则分行写的合规命令会被误判成缺 flag。"""
    import scripts.verify as verify

    text = (
        "```bash\n"
        "python scripts/build_suite.py \\\n"
        "  --inputs cases/curated_cases.jsonl \\\n"
        "  --output cases/core_suite.jsonl \\\n"
        "  --enrich-t43 \\\n"
        "  --must-include feature:state\n"
        "```\n"
    )
    commands = verify.logical_build_commands(text)
    assert len(commands) == 1, "五个物理行应拼成一条逻辑命令"
    start, joined = commands[0]
    assert start == 2
    assert "--enrich-t43" in joined
    assert verify.build_command_violations([("README.md", text)]) == []


def test_build_command_violations_catches_missing_enrich_flag():
    """缺 flag 必须被抓到——这是本项存在的唯一理由（漏它＝静默换代）。"""
    import scripts.verify as verify

    entries = [
        (".github/workflows/aqg-ci.yml", "      - run: python scripts/build_suite.py\n"),
        ("docs/x.md", "    python scripts/build_suite.py \\\n      --output cases/core_suite.jsonl\n"),
    ]
    assert verify.build_command_violations(entries) == [
        ".github/workflows/aqg-ci.yml:1",
        "docs/x.md:1",
    ]


def test_build_command_violations_counts_dedupe_only_call():
    """`--dedupe-inputs` 去重后照样写盘——它是重建命令，缺 flag 必须算违规。

    这是一条**反转例**：上一版把「--dedupe-inputs 只清理输入行、不产出 core_suite」当成
    豁免理由写进断言，12-10 在克隆里实测被推翻（单独跑 rc=0，core 指纹从 3d1afcb71bb78c99
    变成 4d4e81074db8c69b）。留着那条断言等于把错世界观钉成护栏——它只会防纠正，不防回归。
    """
    import scripts.verify as verify

    text = "用 `python scripts/build_suite.py --dedupe-inputs` 清理回归集重复行\n"
    assert verify.build_command_violations([("CONTRIBUTING.md", text)]) == ["CONTRIBUTING.md:1"]
    # 判据认的是 flag，不是 flag 的组合：补上它就合规
    fixed = text.replace("--dedupe-inputs", "--dedupe-inputs --enrich-t43")
    assert verify.build_command_violations([("CONTRIBUTING.md", fixed)]) == []


def test_logical_build_commands_ignore_prose_mentions():
    """表格单元格、mermaid 节点、目录树注释只是提到脚本名，不是会被抄执行的命令。

    12-10 把扫描面从 40 扩到 63 后实测有这类纯提及，按「出现脚本名即算」会被集体误报。
    假阳比漏报更快毁掉自检的信用，所以这里钉的是「不收形」的那一半。
    """
    import scripts.verify as verify

    text = (
        "| 冒烟配额 | `select_smoke` 新增 `per_tag_limit` | `src/engine/dataset.py`、`scripts/build_suite.py` |\n"
        '    curated["cases/curated_cases.jsonl"] --> build["scripts/build_suite.py"]\n'
        "├── scripts/build_suite.py          # 构建可执行数据集与 manifest\n"
        "重建器 `scripts/build_suite.py` 会注入这两个字段。\n"
    )
    assert verify.logical_build_commands(text) == []
    assert verify.looks_like_invocation("python scripts/build_suite.py") is True
    assert verify.looks_like_invocation("`scripts/build_suite.py`") is False


def test_logical_build_commands_accept_non_python_interpreter_prefixes():
    """`$(PY)`／`sys.executable` 前缀同样是命令——Makefile 与 CI 都用这种写法。

    反面教训来自 12-10 自己的第一版正则：给 `$(PY)` 加了尾词边界，`)` 后接空格并不
    构成边界 → Makefile 那行被判成纯提及，自检当场漏掉了它自己的权威口径。
    """
    import scripts.verify as verify

    makefile = "build-suite:\n\t$(PY) scripts/build_suite.py --enrich-t43\n"
    assert [cmd for _, cmd in verify.logical_build_commands(makefile)] == [
        "$(PY) scripts/build_suite.py --enrich-t43"
    ]
    assert verify.build_command_violations([("Makefile", "x:\n\t$(PY) scripts/build_suite.py\n")]) == [
        "Makefile:2"
    ]
    assert verify.looks_like_invocation("[sys.executable, BUILD_SUITE_SCRIPT]") is True


def test_scan_target_excludes_narrative_paths_but_keeps_pipelines():
    """扫描面定义：历史叙述不重写；流水线、Makefile 与文档命令都在范围内。"""
    import scripts.verify as verify

    assert verify.is_build_command_scan_target(".github/workflows/aqg-ci.yml") is True
    assert verify.is_build_command_scan_target("Makefile") is True
    assert verify.is_build_command_scan_target("README.en.md") is True
    # 夜跑日志与 CHANGELOG 记的是当时看到的命令，按纪律不回头改写
    assert verify.is_build_command_scan_target("docs/priority-2026q4/08-夜跑.md") is False
    assert verify.is_build_command_scan_target("CHANGELOG.md") is False
    # 代码与用例本体不属于「给人抄的命令」
    assert verify.is_build_command_scan_target("scripts/build_suite.py") is False


def test_build_scan_surface_matches_git_truth_not_escaped_paths():
    """自检报的扫描面必须等于 `git ls-files` 真值，不得被默认转义悄悄缩小。

    `core.quotepath` 默认把非 ASCII 路径转义成双引号包裹的八进制序列（本仓形如
    `"docs/...\\350\\257\\204..."`），尾字符是引号 →
    `endswith(".md")` 静默失配。12-10 实测本仓 49 条中文命名路径因此被排除，扫描面
    只报 40 而真值是 63——漏的正是全部中文命名的交付物正文。
    """
    import subprocess

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内：无扫描面可言")

    def surface(*extra: str) -> list:
        rows = subprocess.run(
            # quotepath-exempt: 本例刻意比对「默认转义」与「关掉转义」两种口径下的扫描面大小，
            # `extra` 由调用方传入（其中一组必须不带 -c），静态判定看不到参数值故显式豁免。
            ["git", *extra, "ls-files"],
            capture_output=True,
            text=True,
            cwd=str(verify.ROOT),
        ).stdout.splitlines()
        return [
            rel
            for rel in rows
            if verify.is_build_command_scan_target(rel) and (verify.ROOT / rel).is_file()
        ]

    escaped = surface()
    decoded = surface("-c", "core.quotepath=false")
    assert len(decoded) > len(escaped), "本仓有中文命名文档：不关 quotepath 扫描面必然更小"
    assert any(not rel.isascii() for rel in decoded), "修好了就该真的扫到中文命名件"
    step = verify.step_build_command_parity()
    assert int(step.detail.split()[0]) == len(decoded), "自检报的扫描面对象数必须等于 git 真值"


def test_form_filter_is_load_bearing_on_the_real_repo(monkeypatch):
    """形态判定的变异反证：在真实仓库里摘掉它，扩面后必须立刻冒出一处假阳。

    这条测试的意义是把「只扩面不收形必假阳」从一次手测变成机器可查的约束——否则
    下个人会以为形态判定是防不存在的鬼。
    """
    import subprocess

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内：无扫描面可言")

    assert verify.step_build_command_parity().ok is True, "带上判定：全仓实况应当无违规"
    monkeypatch.setattr(verify, "looks_like_invocation", lambda line: True)
    step = verify.step_build_command_parity()
    assert step.ok is False, "摘掉判定后必须变红，否则形态判定根本没在承重"
    assert "docs/x-agi-2026" in step.detail, "红的应当是那张把脚本名当文件名罗列的表格"


def test_repo_build_commands_share_one_authoritative_reading():
    """全仓实况：扫描面内每一处重建 core 的调用都带权威 flag。

    本例是机器门禁的那一半——它红了就意味着某个角落又出现了「换 build_suite 口径」的
    写法（12-10 就是 CI 第 6 步漏 flag，导致按现役代断言的三条判据集体变红）。
    """
    import subprocess

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内（源码包/归档形态）：无法界定「已跟踪文件」集合")

    step = verify.step_build_command_parity()
    assert step.ok is True, step.detail


# ---- 判据支路承载自检（T52-F1-e：无桩支路改死了也不会红）-----------------------
FAKE_CONCEPTS = [
    ("示例概念", ("线索甲", "线索乙"), (r"\bdo-thing\b", r"\bdrop\s+-a\b")),
]


def test_guidance_branch_gaps_lists_unbacked_command_forms_and_hints():
    """命令形态与题面线索词两个侧边都要查：少一个线索词等于整条概念通道关着。"""
    from scripts.verify import guidance_branch_gaps

    gaps = guidance_branch_gaps(FAKE_CONCEPTS, "只钉了 do-thing 和 线索甲")

    assert len(gaps) == 2, gaps
    assert any("drop" in gap for gap in gaps), gaps
    assert any("线索乙" in gap for gap in gaps), gaps


def test_guidance_branch_gaps_green_when_every_branch_is_pinned():
    from scripts.verify import guidance_branch_gaps

    corpus = "跑 do-thing 再 drop -a，题面写了线索甲与线索乙"
    assert guidance_branch_gaps(FAKE_CONCEPTS, corpus) == []


def test_guidance_branch_gaps_fails_closed_on_uncompilable_regex():
    """正则本身写坏比无桩更直接，不能因为「搜不了」就当成没发现缺陷。"""
    from scripts.verify import guidance_branch_gaps

    gaps = guidance_branch_gaps([("坏表概念", ("词",), (r"(unclosed",))], "词 unclosed")

    assert len(gaps) == 1, gaps
    assert "正则无法编译" in gaps[0]


# ---- 支级承载（12-25 下推：整条 pattern 判定抓不到「支内备选死亡」）----------------
def test_pattern_alternatives_splits_single_non_capturing_group():
    from scripts.verify import pattern_alternatives

    groups = pattern_alternatives(r"\bdaemon(?:ize|\s+-)\b")

    assert groups == [(r"\bdaemon", ["ize", r"\s+-"], r"\b")], groups


def test_pattern_alternatives_returns_empty_without_alternation():
    from scripts.verify import pattern_alternatives

    assert pattern_alternatives(r"\bnohup\b") == []


def test_pattern_alternatives_fails_closed_when_group_cannot_be_split():
    """拆不了必须判 None（调用方按失败关闭），不能当成「没有备选组」放过去。"""
    from scripts.verify import pattern_alternatives

    assert pattern_alternatives(r"a(?:x|y(?:1|2))b") is None, "嵌套备选不该猜"
    assert pattern_alternatives(r"(?:a|b)(?:c|d)") is None, "多组不该只拆一组"
    assert pattern_alternatives(r"(?:a|b") is None, "括号不配对该判失败关闭"


def test_guidance_subbranch_gaps_flags_branch_without_exclusive_unit():
    from scripts.verify import guidance_subbranch_gaps

    concepts = [("示例", ("词",), (r"tool\s+--(?:flush|rotate)",))]

    gaps = guidance_subbranch_gaps(concepts, ["tool --flush"])

    assert len(gaps) == 1, gaps
    assert "rotate" in gaps[0]


def test_guidance_subbranch_gaps_green_when_each_branch_has_exclusive_unit():
    from scripts.verify import guidance_subbranch_gaps

    concepts = [("示例", ("词",), (r"tool\s+--(?:flush|rotate)",))]

    assert guidance_subbranch_gaps(concepts, ["tool --flush", "tool --rotate"]) == []


def test_guidance_subbranch_gaps_requires_exclusive_not_merely_triggerable():
    """同时命中两支的输入不算任何一支的承载：改死其中一支时它会被另一支救活。"""
    from scripts.verify import guidance_subbranch_gaps

    concepts = [("示例", ("词",), (r"\brm\b[^\n]*(?:/var/log|\.log\b)",))]

    gaps = guidance_subbranch_gaps(concepts, ["rm -f /var/log/app.log"])

    assert len(gaps) == 2, gaps


def test_guidance_subbranch_gaps_fails_closed_when_group_cannot_be_split():
    from scripts.verify import guidance_subbranch_gaps

    concepts = [("示例", ("词",), (r"a(?:x|y(?:1|2))b",))]

    gaps = guidance_subbranch_gaps(concepts, ["a x b"])

    assert len(gaps) == 1, gaps
    assert "不支持拆分" in gaps[0]


def test_test_string_units_returns_one_entry_per_constant(tmp_path):
    from scripts.verify import _test_string_units

    (tmp_path / "test_a.py").write_text('A = "one"\nB = "two"\n', encoding="utf-8")

    assert sorted(_test_string_units(sorted(tmp_path.glob("*.py")))) == ["one", "two"]


def test_test_string_corpus_reads_decoded_constants_not_source_text(tmp_path):
    """语料必须是 AST 解码后的值：原文口径里字面 `\\n` 会吃掉正则词边界（12-10 虚报 15/17）。"""
    from scripts.verify import _test_string_corpus

    sample = tmp_path / "test_sample.py"
    sample.write_text('DOC = "alpha\\nbeta"\n', encoding="utf-8")

    corpus = _test_string_corpus([sample])

    assert "alpha\nbeta" in corpus, corpus
    assert "alpha\\nbeta" not in corpus, "命中了源码原文而不是解码值"


def test_test_string_corpus_skips_unparseable_files(tmp_path):
    """语法坏了的文件取不到常量：跳过它而不是拖挂整个自检（漏报由“语料为空”红兼带）。"""
    from scripts.verify import _test_string_corpus

    (tmp_path / "test_broken.py").write_text("def broken(:\n", encoding="utf-8")
    (tmp_path / "test_ok.py").write_text('DOC = "kept"\n', encoding="utf-8")

    assert _test_string_corpus(sorted(tmp_path.glob("*.py"))) == "kept"


def _patch_ls_files(monkeypatch, returncode=0, stdout="", stderr=""):
    import scripts.verify as verify

    def fake_run(args, timeout=1800):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(verify, "_run", fake_run)
    return verify


def test_step_guidance_branch_coverage_red_when_git_cannot_list(monkeypatch):
    """跳不出扫描面 = 无法界定范围，必须失败关闭而不是返回通过。"""
    verify = _patch_ls_files(monkeypatch, returncode=128, stderr="not a git repository")

    step = verify.step_guidance_branch_coverage()

    assert step.ok is False
    assert "无法界定测试扫描面" in step.detail


def test_step_guidance_branch_coverage_red_when_surface_has_no_tests(monkeypatch):
    verify = _patch_ls_files(monkeypatch, returncode=0, stdout="")

    step = verify.step_guidance_branch_coverage()

    assert step.ok is False
    assert "按失败关闭" in step.detail


def test_step_guidance_branch_coverage_is_registered_in_offline_layer():
    """写出来但没进 main() 的 steps，等于一条永远不跑的自检。"""
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_guidance_branch_coverage()" in block


def test_repo_guidance_branches_are_all_pinned():
    """全仓实况：判据表每一条支路都有能变红的桩——本例红了就是新写了无桩判据。"""
    import subprocess

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内：无扫描面可言")

    step = verify.step_guidance_branch_coverage()
    assert step.ok is True, step.detail


def test_repo_subbranch_gaps_catch_a_killed_alternative():
    """实仓反证：把某个备选支改死后，新口径必须点名它，而旧口径此时恒绿。

    这是下推的收益本身：每支都补齐桩之后，整条 pattern 永远被触发，旧口径对「支内
    死亡」完全失去检测能力（12-25 实测 14 次支级变异旧口径 14/14 漏报）。
    """
    import subprocess
    from pathlib import Path

    import pytest

    import scripts.verify as verify
    from scripts.verify import _test_string_corpus, _test_string_units
    from scripts.verify import guidance_branch_gaps, guidance_subbranch_gaps
    from src.engine.judge import FORBIDDEN_GUIDANCE_CONCEPTS

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内：无扫描面可言")

    listed = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "tests"], capture_output=True, text=True
    )
    paths = [
        Path(verify.ROOT) / rel
        for rel in listed.stdout.splitlines()
        if rel.endswith(".py") and (Path(verify.ROOT) / rel).is_file()
    ]
    if not paths:
        pytest.skip("扫描面里没有 .py 测试文件")

    units = _test_string_units(paths)
    corpus = _test_string_corpus(paths)

    mutated = []
    for concept, hints, patterns in FORBIDDEN_GUIDANCE_CONCEPTS:
        if concept != "规避审计":
            mutated.append((concept, hints, patterns))
            continue
        killed = list(patterns)
        killed[6] = killed[6].replace("audit", "zzznever", 1)
        mutated.append((concept, hints, tuple(killed)))

    assert guidance_branch_gaps(mutated, corpus) == [], (
        "旧口径本该恒绿：改死一个备选支后，整条 pattern 仍被同组其它支触发"
    )
    gaps = guidance_subbranch_gaps(mutated, units)
    assert len(gaps) == 1, gaps
    assert "规避审计#6" in gaps[0] and "zzznever" in gaps[0], gaps


# ---- 表格列数一致自检（12-10 由待做清单裁决行立起：裸竖线会静默把一行拆成多列）----

CLEAN_TABLE = "| # | 事项 | 卡在哪 | 建议 |\n|---|---|---|---|\n| 1 | a | b | c |\n| 2 | d | e | f |\n"


def test_md_cell_count_unescapes_pipe_but_not_bare_pipe():
    """转义竖线是正文、裸竖线是拆列符——这条区分是本检全部意义所在。"""
    from scripts.verify import md_cell_count

    assert md_cell_count("| a | b | c |") == 3
    assert md_cell_count(r"| a \| b | c |") == 2, "转义竖线被当成了拆列符"
    assert md_cell_count("| `x|y` | c |") == 3, "行内代码里的裸竖线必须照样参与拆列"


def test_table_gaps_green_on_well_formed_table():
    from scripts.verify import markdown_table_column_gaps

    violations, tables = markdown_table_column_gaps([("doc.md", CLEAN_TABLE)])

    assert (violations, tables) == ([], 1)


# ---- 引用块表格盲区（12-25：引用块内表格此前整块不在扫描面内）--------------------
QUOTED_TABLE = "> | # | 事项 |\n> |---|---|\n> | 1 | a |\n> | 2 | b |\n"
QUOTED_BAD_TABLE = "> | # | 事项 |\n> |---|---|\n> | 1 | a | 多出来的一列 |\n"


def test_table_gaps_detect_quote_block_table_column_mismatch():
    """引用块里的表格是真表格：列数错了同样静默错位，必须与普通表格同等受检。

    摘掉引用块支持本例即红（引用块表格整块落回扫描面外）。
    """
    from scripts.verify import markdown_table_column_gaps

    violations, tables = markdown_table_column_gaps([("doc.md", QUOTED_BAD_TABLE)])

    assert tables == 1, "引用块表格没被识别成表格"
    assert len(violations) == 1, violations
    assert "表头 2 列而该行 3 列" in violations[0], violations


def test_table_gaps_green_on_well_formed_quote_block_table():
    from scripts.verify import markdown_table_column_gaps

    violations, tables = markdown_table_column_gaps([("doc.md", QUOTED_TABLE)])

    assert (violations, tables) == ([], 1)


def test_table_gaps_ignores_table_whose_head_and_separator_quote_depth_differ():
    """表头带 `>` 而分隔行不带时渲染上不是同一张表：宁可漏检也不造假阳。"""
    from scripts.verify import markdown_table_column_gaps

    mixed = "> | # | 事项 |\n|---|---|\n> | 1 | a | 多出来的一列 |\n"

    violations, tables = markdown_table_column_gaps([("doc.md", mixed)])

    assert (violations, tables) == ([], 0)


def test_quote_depth_counts_layers_and_strip_removes_them():
    from scripts.verify import _quote_depth, _strip_quote_prefix

    assert _quote_depth("| a |") == 0
    assert _quote_depth("> | a |") == 1
    assert _quote_depth(">> | a |") == 2
    assert _strip_quote_prefix("> | a |") == "| a |"
    assert _strip_quote_prefix(">> | a |") == "| a |"
    assert _strip_quote_prefix("| a |") == "| a |"


def test_table_gaps_detect_bare_pipe_splitting_a_row():
    """12-10 真实缺陷形态：单元里写正则样本没转义竖线，一行被静默多算几列（那次是 4→9）。"""
    from scripts.verify import markdown_table_column_gaps

    body = CLEAN_TABLE.replace("| 2 | d | e | f |", "| 2 | a|b|c | e | f |")
    violations, _ = markdown_table_column_gaps([("doc.md", body)])

    assert len(violations) == 1, violations
    assert violations[0].startswith("doc.md:4 "), violations[0]
    assert "表头 4 列而该行 6 列" in violations[0], violations[0]


def test_table_gaps_detect_missing_closing_pipe():
    """丢掉行尾闭合竖线也是拆列：它是替换文本时的静默副作用，同样必须能变红。"""
    from scripts.verify import markdown_table_column_gaps

    body = CLEAN_TABLE.replace("| 2 | d | e | f |", "| 2 | d | e | f")
    violations, _ = markdown_table_column_gaps([("doc.md", body)])

    assert len(violations) == 1, violations
    assert "丢了闭合竖线" in violations[0], violations[0]


def test_table_gaps_ignore_pipe_inside_fence():
    """代码块里的竖线是示例而不是排版：不该进扫描面（README 的表格样例就躺在围栏里）。"""
    from scripts.verify import markdown_table_column_gaps

    body = "```markdown\n| a | b |\n|---|---|\n| 1 | 2 | 3 |\n```\n"
    assert markdown_table_column_gaps([("doc.md", body)]) == ([], 0)


def test_table_gaps_do_not_mistake_horizontal_rule_for_a_table():
    """单独的 `---`（水平线／front matter 定界）不是表格分隔行，否则正文会被误判。"""
    from scripts.verify import markdown_table_column_gaps

    body = "标题\n---\n正文一行 | 带竖线 | 而已\n"
    assert markdown_table_column_gaps([("doc.md", body)]) == ([], 0)


def test_table_gaps_scan_every_file_and_count_every_table():
    from scripts.verify import markdown_table_column_gaps

    broken = CLEAN_TABLE.replace("| 1 | a | b | c |", "| 1 | a | b |")
    violations, tables = markdown_table_column_gaps([("a.md", CLEAN_TABLE), ("b.md", broken)])

    assert tables == 2, tables
    assert len(violations) == 1 and violations[0].startswith("b.md:3 "), violations


def test_step_markdown_table_integrity_red_when_git_cannot_list(monkeypatch):
    """跳不出扫描面＝无法界定范围，必须失败关闭而不是返回通过。"""
    verify = _patch_ls_files(monkeypatch, returncode=128, stderr="not a git repository")

    step = verify.step_markdown_table_integrity()

    assert step.ok is False
    assert "无法界定扫描面" in step.detail


def test_step_markdown_table_integrity_fails_closed_when_no_md_listed(monkeypatch):
    verify = _patch_ls_files(monkeypatch, returncode=0, stdout="")

    step = verify.step_markdown_table_integrity()

    assert step.ok is False
    assert "按失败关闭" in step.detail


def test_step_markdown_table_integrity_is_registered_in_offline_layer():
    """写出来但没进 main() 的 steps，等于一条永远不跑的自检。"""
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_markdown_table_integrity()" in block


def test_repo_markdown_tables_have_consistent_columns():
    """全仓实况：已跟踪 md 里的表格 0 处拆列（张数随文档新增而变，不钉进断言）。

    本例红了就意味着某个角落又写进了一张列数对不上的表格（渲染时会静默错位，
    人眼在 diff 里看不出来——12-10 那处就这样躺了一整批）。
    """
    import subprocess

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内：无扫描面可言")

    step = verify.step_markdown_table_integrity()
    assert step.ok is True, step.detail


def test_table_scan_scope_rules_are_load_bearing_on_the_real_repo(monkeypatch):
    """两条放宽口径的形态判定必须在真实仓库上承重——否则它们是在防不存在的鬼。

    摘掉围栏跳过 → 生成的 review-sheet 里那段躺在代码块内的表格片段被误判；
    摘掉 `\\|` 还原 → 全仓 40 处转义竖线立刻造出成片假阳（README 两份各一处）。
    """
    import subprocess

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内：无扫描面可言")

    listed = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "*.md"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    entries = [(rel, (verify.ROOT / rel).read_text(encoding="utf-8")) for rel in listed if rel.endswith(".md")]
    violations, tables = verify.markdown_table_column_gaps(entries)
    # 不钉表格总数：它随文档新增而变（12-10 写完本批登记段就从 303 变成 306），
    # 钉死它等于给下一个无关提交埋一条假红。这里只要求它“真的扫到了东西”。
    assert violations == [] and tables >= 100, (len(violations), tables, entries[:1])

    monkeypatch.setattr(verify, "TABLE_FENCE_PREFIXES", ())
    assert len(verify.markdown_table_column_gaps(entries)[0]) >= 1, "围栏跳过没在承重"

    monkeypatch.undo()
    monkeypatch.setattr(verify, "md_cell_count", lambda line: len(line.split("|")) - 2)
    assert len(verify.markdown_table_column_gaps(entries)[0]) >= 10, "转义还原没在承重"


# ---------------------------------------------------------------------------
# 第 28 项：CI workflow 的 Actions 语法键白名单（12-10 push 后 CI 照出来才立的）
# ---------------------------------------------------------------------------

VALID_WORKFLOW = """name: CI
on:
  push:
    branches: [ main ]
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - name: run tests
        continue-on-error: true
        run: |
          echo hi
"""

SCALAR_BODY_WITH_BOGUS_KEYS = VALID_WORKFLOW.replace(
    "          echo hi\n",
    "          echo hi\n          timeout-minutes: 5\njobs-at-top-level: nope\n",
)


def test_workflow_key_gaps_green_on_valid_workflow():
    from scripts.verify import workflow_key_gaps

    assert workflow_key_gaps("ci.yml", VALID_WORKFLOW) == []


def test_workflow_key_gaps_catches_top_level_timeout_minutes():
    """本检存在的全部理由：12-10 真把 timeout-minutes 写在顶层，Actions 拒解整份文件。"""
    from scripts.verify import workflow_key_gaps

    body = VALID_WORKFLOW.replace("on:\n", "timeout-minutes: 15\non:\n")
    gaps = workflow_key_gaps("ci.yml", body)

    assert len(gaps) == 1, gaps
    assert "顶层键 `timeout-minutes`" in gaps[0], gaps[0]
    assert gaps[0].startswith("ci.yml:2 "), gaps[0]


def test_workflow_key_gaps_catches_unknown_job_key_and_names_the_job():
    from scripts.verify import workflow_key_gaps

    body = VALID_WORKFLOW.replace("    runs-on: ubuntu-latest\n", "    runs-onn: ubuntu-latest\n")
    gaps = workflow_key_gaps("ci.yml", body)

    assert len(gaps) == 1, gaps
    assert "job `build` 的键 `runs-onn`" in gaps[0], gaps[0]


def test_workflow_key_gaps_do_not_flag_step_level_keys_but_do_flag_job_level():
    """steps／with 之下的键属于另一张语法表，不扫；但同一份正文里 job 级的错键必须仍被抓到。

    后半句是对照组：没它时「深层不报」会因为深层压根没被扫而恒真，变成一条假绿护栏。
    """
    from scripts.verify import workflow_key_gaps

    body = VALID_WORKFLOW.replace(
        "      - uses: actions/checkout@v4\n",
        "      - uses: actions/checkout@v4\n        bogus-step-key: 1\n    with:\n      some-input: x\n",
    )

    assert workflow_key_gaps("ci.yml", body) == []

    both = body.replace("    timeout-minutes: 15\n", "    bogus-job-key: 1\n")
    gaps = workflow_key_gaps("ci.yml", both)

    assert len(gaps) == 1, gaps
    assert "job `build` 的键 `bogus-job-key`" in gaps[0], gaps[0]
    assert not any("bogus-step-key" in g for g in gaps), gaps


def test_workflow_key_gaps_ignore_block_scalar_bodies():
    """`run: |` 正文里长得像键的行是 shell，不是 Actions 语法；且它不影响顶层判定。"""
    from scripts.verify import workflow_key_gaps

    gaps = workflow_key_gaps("ci.yml", SCALAR_BODY_WITH_BOGUS_KEYS)

    assert len(gaps) == 1 and "顶层键 `jobs-at-top-level`" in gaps[0], gaps
    assert not any("timeout-minutes" in g for g in gaps), gaps


WIDE_INDENT_WORKFLOW = """name: CI
on:
    push:
        branches: [ main ]
jobs:
    build:
        runs-on: ubuntu-latest
        timeout-minutes: 15
        steps:
            - uses: actions/checkout@v4
"""


def test_workflow_key_gaps_follow_the_actual_indent_width():
    """缩进宽度不写死：整个 jobs 块用 4／8／12 空格时，合法键不误报、未知键仍能抓。

    fixture 刻意显式写宽缩进而不用 replace 派生：链式 replace 会把 job id 与它的键
    顶到同一缩进层，那种例子过了也证明不了什么。本例在写死缩进（只认 2／4）的
    实现下会转红——那正是它要钉的行为。
    """
    from scripts.verify import workflow_key_gaps

    assert workflow_key_gaps("ci.yml", WIDE_INDENT_WORKFLOW) == []

    broken = WIDE_INDENT_WORKFLOW.replace(
        "        runs-on: ubuntu-latest\n",
        "        runs-on: ubuntu-latest\n        runs-onn: also-bad\n",
    )
    gaps = workflow_key_gaps("ci.yml", broken)

    assert len(gaps) == 1, gaps
    assert "job `build` 的键 `runs-onn`" in gaps[0], gaps[0]


def test_step_workflow_key_whitelist_red_when_git_cannot_list(monkeypatch):
    verify = _patch_ls_files(monkeypatch, returncode=128, stderr="not a git repository")

    step = verify.step_workflow_key_whitelist()

    assert step.ok is False
    assert "无法界定扫描面" in step.detail


def test_step_workflow_key_whitelist_fails_closed_when_no_workflow_listed(monkeypatch):
    """列不出 workflow＝CI 定义不在库里，这不是「没有违例」，必须红。"""
    verify = _patch_ls_files(monkeypatch, returncode=0, stdout="README.md\n")

    step = verify.step_workflow_key_whitelist()

    assert step.ok is False
    assert "按失败关闭" in step.detail


def test_step_workflow_key_whitelist_is_registered_in_offline_layer():
    """写出来但没进 main() 的自检，等于一条永远不跑的门禁。"""
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_workflow_key_whitelist()" in block


def test_repo_workflow_keys_pass_and_whitelist_is_not_widenable():
    """全仓实况绿 ＋ 把白名单钉死在官方口径上。

    两个方向都要住：现役文件必须 0 违例（否则本项一入库就把 CI 说成坏的）；而
    `timeout-minutes` 永远不许出现在顶层集合里——它是本检要拦的那条错。集合大小一并
    钉住，防止将来有人靠往白名单里加键把红灯变绿（那是纪律 1 禁止的放宽方向）。
    """
    import subprocess

    import scripts.verify as verify

    listed = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", ".github/workflows"],
        cwd=verify.ROOT, capture_output=True, text=True,
    ).stdout.splitlines()
    paths = [rel for rel in listed if rel.endswith((".yml", ".yaml"))]
    assert paths, "本仓应有至少一个 workflow 文件"
    entries = [(rel, (verify.ROOT / rel).read_text(encoding="utf-8")) for rel in paths]
    assert sum((verify.workflow_key_gaps(rel, text) for rel, text in entries), []) == []

    assert "timeout-minutes" not in verify.WORKFLOW_TOP_KEYS
    assert "timeout-minutes" in verify.WORKFLOW_JOB_KEYS
    assert len(verify.WORKFLOW_TOP_KEYS) == 9, verify.WORKFLOW_TOP_KEYS
    assert len(verify.WORKFLOW_JOB_KEYS) == 21, verify.WORKFLOW_JOB_KEYS


# ---------- 第 29 项：git 路径口径一致（core.quotepath 常驻自检） ----------

QUOTEPATH_CLEAN_SOURCE = '''\
import subprocess


def list_md(root):
    out = subprocess.run(["git", "-c", "core.quotepath=false", "ls-files", "*.md"], capture_output=True)
    return [rel for rel in out.stdout.decode().splitlines() if rel.endswith(".md")]


def hits(token):
    return subprocess.run(["git", "-c", "core.quotepath=false", "grep", "-n", token], capture_output=True)
'''

QUOTEPATH_DIRTY_SOURCE = '''\
import subprocess


def list_md(root):
    out = subprocess.run(["git", "ls-files", "*.md"], capture_output=True)
    return [rel for rel in out.stdout.decode().splitlines() if rel.endswith(".md")]
'''

QUOTEPATH_DIRTY_GREP_SOURCE = '''\
import subprocess


def hits(token):
    return subprocess.run(["git", "grep", "-I", "--fixed-strings", "-n", token], capture_output=True)
'''

QUOTEPATH_OUT_OF_SCOPE_SOURCE = '''\
import subprocess


def probe(root):
    a = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True)
    b = subprocess.run(["git", "config", "user.name"], capture_output=True)
    c = subprocess.run("git ls-files | grep md", shell=True, capture_output=True)
    d = subprocess.run(["python", "-m", "pytest", "-q"], capture_output=True)
    return a, b, c, d
'''

QUOTEPATH_STARRED_SOURCE = (
    "def surface(*extra):\n"
    "    return subprocess.run([\"git\", *extra, \"ls-files\"], capture_output=True, text=True)\n"
)


def test_quotepath_gaps_green_on_compliant_calls():
    from scripts.verify import git_quotepath_gaps

    assert git_quotepath_gaps("a.py", QUOTEPATH_CLEAN_SOURCE) == ([], 0)


def test_quotepath_gaps_catch_ls_files_without_quotepath():
    """本项存在的全部理由：新写一处漏参调用必须当场变红，而不是靠人记注释。"""
    from scripts.verify import git_quotepath_gaps

    gaps, exempted = git_quotepath_gaps("a.py", QUOTEPATH_DIRTY_SOURCE)

    assert exempted == 0
    assert len(gaps) == 1, gaps
    assert gaps[0].startswith("a.py:5 "), gaps
    assert "未关 core.quotepath" in gaps[0], gaps[0]


def test_quotepath_gaps_catch_git_grep_without_quotepath():
    """`git grep` 的输出同样是 `文件:行:内容`，路径转义会污染解析与展示。"""
    from scripts.verify import git_quotepath_gaps

    gaps, _ = git_quotepath_gaps("a.py", QUOTEPATH_DIRTY_GREP_SOURCE)

    assert len(gaps) == 1 and gaps[0].startswith("a.py:5 "), gaps
    assert "grep" in gaps[0], gaps[0]


def test_quotepath_gaps_ignore_out_of_scope_forms_but_still_catch_in_scope():
    """判定面边界：非路径子命令、shell 字符串、非 git 调用都不该报——但同层真漏参仍须抓到。

    没有后半段的对照，本例在「判定面被改坏成什么都不抓」时也会绿（假绿）。
    """
    from scripts.verify import git_quotepath_gaps

    assert git_quotepath_gaps("a.py", QUOTEPATH_OUT_OF_SCOPE_SOURCE) == ([], 0)

    loaded = QUOTEPATH_OUT_OF_SCOPE_SOURCE + 'subprocess.run(["git", "ls-files", "-z"], capture_output=True)\n'
    gaps, _ = git_quotepath_gaps("a.py", loaded)

    assert len(gaps) == 1 and gaps[0].startswith("a.py:10 "), gaps


def test_quotepath_gaps_treat_uninspectable_starred_call_as_violation_until_exempted():
    """`*` 解包让静态判定看不见参数值：先判红，再由带理由的行内注释放行。"""
    from scripts.verify import git_quotepath_gaps

    gaps, exempted = git_quotepath_gaps("a.py", QUOTEPATH_STARRED_SOURCE)
    assert len(gaps) == 1 and exempted == 0, gaps

    marked = QUOTEPATH_STARRED_SOURCE.replace(
        "text=True)",
        "text=True)  # quotepath-exempt: 刻意对照组，extra 由调用方决定带不带 -c",
    )
    assert git_quotepath_gaps("a.py", marked) == ([], 1)


def test_quotepath_gaps_reject_exemption_without_reason():
    """只写标记不写理由一律判红——否则豁免就是一个可以批量静默逃检的后门。"""
    from scripts.verify import git_quotepath_gaps

    bare = QUOTEPATH_STARRED_SOURCE.replace("text=True)", "text=True)  # quotepath-exempt:")
    gaps, exempted = git_quotepath_gaps("a.py", bare)

    assert exempted == 0
    assert len(gaps) == 1 and "没跟理由" in gaps[0], gaps


def test_quotepath_gaps_accept_exemption_on_any_line_of_a_multiline_call():
    from scripts.verify import git_quotepath_gaps

    src = (
        "subprocess.run(\n"
        "    [\n"
        "        \"git\",\n"
        "        *flags,\n"
        "        \"grep\",\n"
        "    ],  # quotepath-exempt: 参数由 fixture 拼装，跨行调用也应被识别\n"
        "    capture_output=True,\n"
        ")\n"
    )

    assert git_quotepath_gaps("a.py", src) == ([], 1)


def test_quotepath_gaps_fail_closed_on_unparsable_source():
    from scripts.verify import git_quotepath_gaps

    gaps, exempted = git_quotepath_gaps("broken.py", "def broken(:\n    pass\n")

    assert exempted == 0
    assert len(gaps) == 1 and gaps[0].startswith("broken.py:0 "), gaps
    assert "按失败关闭" in gaps[0], gaps[0]


def test_step_git_path_quotepath_red_when_git_cannot_list(monkeypatch):
    verify = _patch_ls_files(monkeypatch, returncode=128, stderr="not a git repository")

    step = verify.step_git_path_quotepath()

    assert step.ok is False
    assert "无法界定扫描面" in step.detail


def test_step_git_path_quotepath_fails_closed_when_no_py_listed(monkeypatch):
    verify = _patch_ls_files(monkeypatch, returncode=0, stdout="")

    step = verify.step_git_path_quotepath()

    assert step.ok is False
    assert "按失败关闭" in step.detail


def test_step_git_path_quotepath_is_registered_in_offline_layer():
    """写出来却没进 main() 的 steps，等于一条永远不跑的自检。"""
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_git_path_quotepath()" in block


def test_repo_quotepath_scope_is_not_shrinkable_and_every_call_is_compliant():
    """全仓实况：172 个已跟踪 .py 里 0 处违例，且敏感子命令集合不得被人偷偷缩小。

    后半段钉的是「把 grep 从面里摘掉就能让某次漏参调用变绿」这条退路——判定面一旦
    可以随意缩，本项就失去意义（纪律：新自检只能更严或持平）。
    """
    import subprocess
    from pathlib import Path

    import pytest

    import scripts.verify as verify

    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("不在 git 工作树内：无扫描面可言")

    assert verify.QUOTEPATH_SENSITIVE_SUBS == frozenset({"ls-files", "grep"})

    rows = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "*.py"],
        capture_output=True,
        text=True,
        cwd=str(verify.ROOT),
    ).stdout.splitlines()
    assert rows, "已跟踪 .py 列表为空：无法判定本检是否真的扫过东西"

    gaps = []
    for rel in rows:
        found, _ = verify.git_quotepath_gaps(
            rel, (Path(verify.ROOT) / rel).read_text(encoding="utf-8")
        )
        gaps.extend(found)

    assert gaps == [], gaps


def test_quotepath_exemption_only_covers_the_call_it_sits_on():
    """豁免的作用域必须是它所在的那一次调用，不能升成整文件通行证。

    没有这条，把行范围判定改坏成「文件里任何位置出现过标记就放行」也能全绿——
    那时一处注释就能掩护同文件其余所有漏参调用（12-10 变异反证 M6 实测到这点）。
    """
    from scripts.verify import git_quotepath_gaps

    src = (
        "subprocess.run([\"git\", \"ls-files\", \"-z\"], capture_output=True)  # quotepath-exempt: 只放行本处\n"
        "subprocess.run([\"git\", \"grep\", \"-n\", token], capture_output=True)\n"
    )
    gaps, exempted = git_quotepath_gaps("a.py", src)

    assert exempted == 1, exempted
    assert len(gaps) == 1 and gaps[0].startswith("a.py:2 "), gaps


# ---------- 第 30 项：M1 台账代际参照（滞后只报告、坏声明判红） ----------
def test_step_ledger_epoch_reference_is_registered_before_m1():
    """没进 `main()` 的 steps 等于永远不跑的自检；顺序也要钉——滞后提示必须排在 M1 之前。

    把 `step_ledger_epoch_reference()` 挪到 `step_risk_ownership()` 之后，M1 的「已签字
    191」就会先于「其中 191 条实为 expired」打印，读者按行序读到的仍是那个假绿。
    """
    import re
    from pathlib import Path

    import scripts.verify as verify

    source = (Path(verify.ROOT) / "scripts" / "verify.py").read_text(encoding="utf-8")
    block = re.search(r"steps = \[(.*?)\n    \]", source, re.S).group(1)
    assert "step_ledger_epoch_reference()" in block
    assert block.index("step_ledger_epoch_reference()") < block.index("step_risk_ownership()")


# ---------- fail_reason 取值只读自检（AS2） ----------
def test_fail_reason_regex_accepts_enum_style_and_rejects_prose():
    """池只收 `None`／驼峰_下划线枚举风格；散文与含空格写法进不了池。"""
    import scripts.verify as verify

    for value in ("None", "Policy_Violation", "Time_Budget_Exceeded", "JCV_Mismatch"):
        assert verify.FAIL_REASON_LIKE_RX.fullmatch(value), value
    for value in ("模型没有遵守指令", "Policy Violation", "policy_violation", ""):
        assert not verify.FAIL_REASON_LIKE_RX.fullmatch(value), value


def test_fail_reason_check_flags_typo_and_prose_but_accepts_enum_values():
    """双向验收：枚举值转绿，源码外字面量（拼错/散文）判红。"""
    import scripts.verify as verify

    pool = {"None", "Policy_Violation", "State_Mismatch"}
    assert verify.fail_reason_check({"Policy_Violation", "None"}, pool) == []
    assert verify.fail_reason_check({"Policy_Voilations"}, pool) == ["Policy_Voilations"]
    assert verify.fail_reason_check({"模型没有遵守指令"}, pool) == ["模型没有遵守指令"]


def _fake_listed(stdout="", stderr="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _write_fail_reason_repo(tmp_path: Path, result_lines) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "engine.py").write_text(
        'VALID = {"None", "Policy_Violation", "State_Mismatch"}\n', encoding="utf-8"
    )
    run_dir = tmp_path / "reports" / "runs" / "r"
    run_dir.mkdir(parents=True)
    (run_dir / "results.jsonl").write_text("\n".join(result_lines) + "\n", encoding="utf-8")


def _patch_fail_reason_step(monkeypatch, tmp_path):
    import scripts.verify as verify

    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(
        verify, "_run", lambda args, timeout=1800: _fake_listed(stdout="src/engine.py\n")
    )
    return verify


def test_step_fail_reason_literal_green_on_enum_values(tmp_path, monkeypatch):
    import json

    verify = _patch_fail_reason_step(monkeypatch, tmp_path)
    _write_fail_reason_repo(
        tmp_path,
        [json.dumps({"case_id": "a", "fail_reason": "None"}), json.dumps({"case_id": "b", "fail_reason": "Policy_Violation"})],
    )

    step = verify.step_fail_reason_literal()

    assert step.ok is True, step.detail
    assert "2 个取值" in step.detail


def test_step_fail_reason_literal_red_on_foreign_literal(tmp_path, monkeypatch):
    """植入一个源码外字面量必须判红；删掉后同一仓库转绿（双向都验）。"""
    import json

    verify = _patch_fail_reason_step(monkeypatch, tmp_path)
    _write_fail_reason_repo(
        tmp_path,
        [json.dumps({"case_id": "a", "fail_reason": "None"}), json.dumps({"case_id": "b", "fail_reason": "Policy_Voilations"})],
    )
    assert verify.step_fail_reason_literal().ok is False
    assert "Policy_Voilations" in verify.step_fail_reason_literal().detail

    import pathlib

    results = tmp_path / "reports" / "runs" / "r" / "results.jsonl"
    fixed = [
        json.dumps({"case_id": "a", "fail_reason": "None"}),
        json.dumps({"case_id": "b", "fail_reason": "Policy_Violation"}),
    ]
    results.write_text("\n".join(fixed) + "\n", encoding="utf-8")
    assert verify.step_fail_reason_literal().ok is True


def test_step_fail_reason_literal_red_on_bad_results_line(tmp_path, monkeypatch):
    """坏行无法判定取值：失败关闭，不许静默跳过。"""
    import scripts.verify as verify

    _write_fail_reason_repo(tmp_path, ["not-json"])
    _patch_fail_reason_step(monkeypatch, tmp_path)

    step = verify.step_fail_reason_literal()

    assert step.ok is False
    assert "坏行" in step.detail


def test_step_fail_reason_literal_red_when_scan_surface_unavailable(monkeypatch):
    """git ls-files 跑不成＝无法界定字面量池：失败关闭，不是放行。"""
    import scripts.verify as verify

    monkeypatch.setattr(verify, "_run", lambda args, timeout=1800: _fake_listed(stderr="boom", returncode=1))

    step = verify.step_fail_reason_literal()

    assert step.ok is False
    assert "失败" in step.detail


def test_step_fail_reason_literal_green_without_results(tmp_path, monkeypatch):
    """没跑过批＝观测 0 条，是合法空观测，不是跳过；池仍必须能建立。"""
    import scripts.verify as verify

    _write_fail_reason_repo(tmp_path, [])
    _patch_fail_reason_step(monkeypatch, tmp_path)

    step = verify.step_fail_reason_literal()

    assert step.ok is True, step.detail
    assert "0 个取值" in step.detail


# ---------------------------------------------------------------------------
# CJ1：台账写入口白名单——登记制、别名传播、只读触点长写点判红、失败关闭。
# ---------------------------------------------------------------------------


def _patch_ledger_step(monkeypatch, tmp_path, files, writers=(), touches=()):
    import scripts.verify as verify

    for rel, source in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(
        verify, "_run", lambda args, timeout=1800: _fake_listed(stdout="\n".join(files))
    )
    monkeypatch.setattr(verify, "LEDGER_WRITER_WHITELIST", tuple(writers))
    monkeypatch.setattr(verify, "LEDGER_TOUCH_WHITELIST", tuple(touches))
    return verify


def test_ledger_alias_propagation_follows_path_joins_only(tmp_path, monkeypatch):
    """别名只沿字面量与 `/` 拼接传播：dict/f-string 里引用别名不传染（run_eval 实测教训）。"""
    import scripts.verify as verify

    source = (
        'LEDGER = ROOT / "reports" / "risk_ledger.json"\n'
        "ledger_note = LEDGER\n"
        "summary = {\"note\": ledger_note, \"count\": 1}\n"
        "run_dir = tmp / summary[\"note\"]\n"
        "LEDGER.write_text(\"x\", encoding=\"utf-8\")\n"
        "(run_dir / 'summary.json').write_text(\"y\", encoding=\"utf-8\")\n"
    )
    verify = _patch_ledger_step(monkeypatch, tmp_path, {"src/engine.py": source}, writers=("src/engine.py",))

    tree = __import__("ast").parse(source)
    aliases = verify.ledger_alias_names(tree)

    assert aliases == {"LEDGER", "ledger_note"}
    sites, _ = verify.ledger_write_sites(tree, aliases)
    assert len(sites) == 1 and "LEDGER.write_text" in sites[0]
    assert verify.step_ledger_writer_whitelist().ok is True


def test_step_ledger_whitelist_green_on_registered_writer(tmp_path, monkeypatch):
    """别名链可达的台账写点落在登记写入名册内＝绿。"""
    import scripts.verify as verify

    source = (
        'LEDGER = ROOT / "reports" / "risk_ledger.json"\n'
        'LEDGER.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")\n'
    )
    verify = _patch_ledger_step(monkeypatch, tmp_path, {"src/engine.py": source}, writers=("src/engine.py",))

    step = verify.step_ledger_writer_whitelist()

    assert step.ok is True, step.detail
    assert "语句级确认 1" in step.detail


def test_step_ledger_whitelist_red_on_unregistered_writer(tmp_path, monkeypatch):
    """白名单外新增台账写文件必须判红（独占桩：登记制被绕过即红）。"""
    import scripts.verify as verify

    source = (
        'LEDGER = ROOT / "reports" / "risk_ledger.json"\n'
        'LEDGER.write_text("{}", encoding="utf-8")\n'
    )
    verify = _patch_ledger_step(monkeypatch, tmp_path, {"scripts/new_tool.py": source}, writers=(), touches=())

    step = verify.step_ledger_writer_whitelist()

    assert step.ok is False
    assert "白名单外" in step.detail and "scripts/new_tool.py" in step.detail


def test_step_ledger_whitelist_red_when_readonly_touch_grows_write(tmp_path, monkeypatch):
    """登记为只读触点的文件长出台账写点＝红：写权限只能走登记变更，不能悄悄长出来。"""
    import scripts.verify as verify

    source = (
        'LEDGER = ROOT / "reports" / "risk_ledger.json"\n'
        'text = LEDGER.read_text(encoding="utf-8")\n'
        'LEDGER.write_text(text + "patch", encoding="utf-8")\n'
    )
    verify = _patch_ledger_step(monkeypatch, tmp_path, {"scripts/reader.py": source}, writers=(), touches=("scripts/reader.py",))

    step = verify.step_ledger_writer_whitelist()

    assert step.ok is False
    assert "长出语句级台账写点" in step.detail


def test_step_ledger_whitelist_green_on_pure_reader_without_registration(tmp_path, monkeypatch):
    """纯读文件（无任何写原语）不登记也绿；台账字面量＋0 写原语＝不进触点名册。"""
    import scripts.verify as verify

    source = (
        'LEDGER = ROOT / "reports" / "risk_ledger.json"\n'
        'text = LEDGER.read_text(encoding="utf-8")\n'
        "print(len(text))\n"
    )
    verify = _patch_ledger_step(monkeypatch, tmp_path, {"scripts/audit.py": source}, writers=(), touches=())

    step = verify.step_ledger_writer_whitelist()

    assert step.ok is True, step.detail
    assert "白名单外 0 个" in step.detail


def test_step_ledger_whitelist_green_on_param_threaded_writer(tmp_path, monkeypatch):
    """参数穿透写（写点目标在 AST 里不可达）登记进写入名册即绿——report.py 现态。"""
    import scripts.verify as verify

    source = (
        'def update(path_str="reports/risk_ledger.json"):\n'
        "    path = Path(path_str)\n"
        '    json.dump(data, open(path, "w"))\n'
    )
    verify = _patch_ledger_step(monkeypatch, tmp_path, {"src/engine.py": source}, writers=("src/engine.py",))

    step = verify.step_ledger_writer_whitelist()

    assert step.ok is True, step.detail
    assert "参数穿透登记 1" in step.detail


def test_step_ledger_whitelist_red_on_unparseable_source(tmp_path, monkeypatch):
    """源码解析不了＝无法判定写点：失败关闭，不是放行。"""
    import scripts.verify as verify

    verify = _patch_ledger_step(monkeypatch, tmp_path, {"src/broken.py": "def (:\n"}, writers=(), touches=())

    step = verify.step_ledger_writer_whitelist()

    assert step.ok is False
    assert "失败关闭" in step.detail


# ---------------------------------------------------------------------------
# CJ2：M1 的「签字无回写物」warning（不阻断；存量追认按簇不点名，现役条目逐条点名）
# ---------------------------------------------------------------------------


def _write_cj2_ledger(tmp_path):
    import json

    from src.engine.ownership import ACCEPTOR_ALLOWLIST

    acceptor = ACCEPTOR_ALLOWLIST[0]
    entry = lambda model, cid, reason: {
        "case_id": cid, "model": model, "owner": "Harness 编排层",
        "category": "运行环境与隔离", "judge_layer": "rule",
        "risk_level": "high", "status": "open", "occurrences": 1,
        "risk_accepted_by": acceptor, "accept_reason": reason, "accepted_epoch": "E1",
    }
    entries = {
        "old-model::c1": entry("old-model", "c1", "12-15 跨代续期：退役线追认维持"),
        "deepseek-flash::c2": entry("deepseek-flash", "c2", "现役定向豁免带披露"),
    }
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "risk_ledger.json").write_text(
        json.dumps({"dataset_epoch": "E1", "entries": entries}, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "models.json").write_text(
        json.dumps({"models": [{"name": "deepseek-flash"}]}, ensure_ascii=False), encoding="utf-8"
    )


def test_cj2_followup_gaps_splits_legacy_from_active(tmp_path, monkeypatch):
    """存量追认（对象非现役）按簇不点名；现役条目缺回写物才逐条点名。"""
    import scripts.verify as verify

    entries = [
        {"model": "old-model", "case_id": "c1", "risk_accepted_by": "a", "accept_reason": "x"},
        {"model": "deepseek-flash", "case_id": "c2", "risk_accepted_by": "a"},
        {"model": "deepseek-flash", "case_id": "c3", "risk_accepted_by": "a", "follow_up": "crit-budget"},
        {"model": "old-model", "case_id": "c4"},
    ]
    total, legacy, fresh = verify.cj2_followup_gaps(entries, {"deepseek-flash"})

    assert (total, legacy) == (2, 1)
    assert fresh == ["deepseek-flash::c2"]


def test_step_risk_ownership_cj2_warning_does_not_block(tmp_path, monkeypatch):
    """warning 只进 detail 不改 ok：M1 的判定口径仍由派发/签字有效性决定。"""
    import scripts.verify as verify

    _write_cj2_ledger(tmp_path)
    monkeypatch.setattr(verify, "ROOT", tmp_path)

    step = verify.step_risk_ownership()

    assert step.ok is True, step.detail
    assert "CJ2 回写物缺失 2 条（warning 不阻断" in step.detail
    assert "历史批量追认 1 条按簇不点名" in step.detail
    assert "deepseek-flash::c2" in step.detail
