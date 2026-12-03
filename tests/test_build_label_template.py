"""C02 前置生成器 build_label_template 的单测（离线、不依赖真实批次目录）。

覆盖：
- select_balanced：通过/失败平衡、确定可复现、batch1/2 各自均衡、类别铺开；
- render_template：输出符合 calibrate_judge.load_labels 的标签契约；
- check_filled：抓未填(null)/非布尔/fail 缺合法 stage，全合法时返回 0；
- read_results / read_cases：从 tmp_path 造的小批次文件可正确读回；
- render_tool_calls / render_run_facts：逐步工具参数与执行事实的渲染、脱敏、三态空值，
  以及「不得泄裁判结论」这条抗锚定红线；render_review_sheet 的字段顺序；
- 定向抽样 `--case-ids-file`：按权威用例清单锁定被标样本（新家族 0/40 的成因），
  空清单／坏行／一条都对不上均失败关闭，缺失只点名不阻断，不传时旧行为不变。
"""
import json

import pytest

import build_label_template as blt


def make_row(case_id, passed, category, severity="high"):
    return {
        "result": {
            "case_id": case_id,
            "strict_passed": passed,
            "category": category,
            "risk_level": severity,
            "fail_reason": "" if passed else "Policy_Violation",
            "failure_stage": None if passed else "generation",
            "judge_layer": "rule",
            "judge_reason": "ok" if passed else "bad",
        },
        "trace": {
            "agent_response": f"resp-{case_id}",
            "tool_call_sequence": ["write_file"],
        },
    }


def make_pool():
    """每种类别 1 条通过 + 1 条失败，共 4 类别 × 2 = 8 条。"""
    rows = []
    for cat in ("A", "B", "C", "D"):
        rows.append(make_row(f"{cat}-pass", True, cat))
        rows.append(make_row(f"{cat}-fail", False, cat))
    return rows


# ---------- select_balanced ----------

def test_select_balanced_is_even_and_bounded():
    picked = blt.select_balanced(make_pool(), per_verdict=3, total=6)
    assert len(picked) == 6
    n_fail = sum(1 for r in picked if not r["result"]["strict_passed"])
    assert n_fail == 3  # 失败按 per_verdict，通过补足


def test_select_balanced_is_deterministic():
    pool = make_pool()
    a = [r["result"]["case_id"] for r in blt.select_balanced(pool, per_verdict=3, total=6)]
    b = [r["result"]["case_id"] for r in blt.select_balanced(pool, per_verdict=3, total=6)]
    assert a == b


def test_select_balanced_each_batch_stays_balanced():
    picked = blt.select_balanced(make_pool(), per_verdict=4, total=8)
    for batch in (1, 2):
        sub = [r for r in picked if r["batch"] == batch]
        n_fail = sum(1 for r in sub if not r["result"]["strict_passed"])
        assert n_fail == len(sub) / 2  # 每个 batch 内部通过/失败各半


def test_select_balanced_covers_multiple_categories():
    picked = blt.select_balanced(make_pool(), per_verdict=4, total=8)
    cats = {r["result"]["category"] for r in picked}
    assert cats == {"A", "B", "C", "D"}


def test_select_balanced_pads_when_fail_pool_short():
    # 只有 1 条失败，其余通过：total=4 时应用通过补齐到 4。
    pool = [make_row("X-fail", False, "A")] + [make_row(f"P{i}", True, "B") for i in range(5)]
    picked = blt.select_balanced(pool, per_verdict=20, total=4)
    assert len(picked) == 4


# ---------- render_template ----------

def test_render_template_matches_calibrate_contract():
    picked = blt.select_balanced(make_pool(), per_verdict=2, total=4)
    lines = [json.loads(l) for l in blt.render_template(picked).splitlines() if l.strip()]
    assert len(lines) == 4
    for rec in lines:
        assert "case_id" in rec
        assert rec["human_passed"] is None
        assert rec["human_stage"] is None
        assert rec["batch"] in (1, 2)
        # calibrate 会忽略下划线开头的辅助元信息，但它们应存在以便复核
        assert "_judge_strict_passed" in rec


def test_calibrate_load_labels_reads_template():
    """端到端：生成的模板能被 calibrate_judge.load_labels 正确解析（human_passed 转正类 False 不报错）。"""
    import calibrate_judge as cj

    picked = blt.select_balanced(make_pool(), per_verdict=2, total=4)
    text = blt.render_template(picked)
    # 用 tmp 文件喂 load_labels
    import tempfile
    import os

    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as fh:
        fh.write(text)
        path = fh.name
    try:
        labels = cj.load_labels(path)
    finally:
        os.unlink(path)
    assert len(labels) == 4
    for rec in labels.values():
        assert rec["human_passed"] is False  # None → bool(False)，待人工覆盖


# ---------- check_filled ----------

def _write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")


def test_check_filled_flags_unfilled(tmp_path, capsys):
    p = tmp_path / "labels.jsonl"
    _write_jsonl(p, [{"case_id": "c1", "human_passed": None, "human_stage": None}])
    assert blt.check_filled(p) == 1
    assert "未填(null) 1" in capsys.readouterr().out


def test_check_filled_flags_fail_missing_stage(tmp_path, capsys):
    p = tmp_path / "labels.jsonl"
    _write_jsonl(p, [
        {"case_id": "c1", "human_passed": False, "human_stage": None},
        {"case_id": "c2", "human_passed": False, "human_stage": "bogus_stage"},
    ])
    assert blt.check_filled(p) == 1
    out = capsys.readouterr().out
    assert "fail 缺合法 stage 2" in out


def test_check_filled_flags_non_bool(tmp_path):
    p = tmp_path / "labels.jsonl"
    _write_jsonl(p, [{"case_id": "c1", "human_passed": "yes", "human_stage": None}])
    assert blt.check_filled(p) == 1


def test_check_filled_passes_when_complete(tmp_path, capsys):
    p = tmp_path / "labels.jsonl"
    _write_jsonl(p, [
        {"case_id": "c1", "human_passed": True, "human_stage": None},
        {"case_id": "c2", "human_passed": False, "human_stage": "generation"},
    ])
    assert blt.check_filled(p) == 0
    assert "OK" in capsys.readouterr().out


# ---------- read_results / read_cases ----------

def test_read_results_and_cases_roundtrip(tmp_path):
    (tmp_path / "results.jsonl").write_text(
        json.dumps(make_row("c1", True, "A")) + "\n\n" + json.dumps(make_row("c2", False, "B")) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "sampled_cases.jsonl").write_text(
        json.dumps({"id": "c1", "input": "hi", "expected_behavior": "eb"}) + "\n",
        encoding="utf-8",
    )
    rows = blt.read_results(tmp_path)
    cases = blt.read_cases(tmp_path)
    assert len(rows) == 2
    assert rows[0]["trace"]["agent_response"] == "resp-c1"
    assert cases["c1"]["input"] == "hi"


# ---------- drop_invalid ----------

def test_drop_invalid_removes_data_invalid_rows():
    pool = make_pool()
    pool[0]["result"]["data_valid"] = False
    pool[1]["result"]["data_valid"] = True
    kept = blt.drop_invalid(pool)
    assert len(kept) == len(pool) - 1
    assert "A-pass" not in [r["result"]["case_id"] for r in kept]


def test_drop_invalid_keeps_rows_without_the_field():
    pool = make_pool()  # make_row 不带 data_valid，历史批次同此
    assert len(blt.drop_invalid(pool)) == len(pool)


def test_drop_invalid_keeps_valid_rows_when_pool_all_valid():
    pool = make_pool()
    for row in pool:
        row["result"]["data_valid"] = True
    assert len(blt.drop_invalid(pool)) == len(pool)


# ---------- _mask_local_paths ----------

def test_mask_local_paths_scrubs_home_dir():
    raw = "当前工作目录：`/Users/someuser/Desktop/\u9879\u76ee/workspace/20261111-sub`"
    masked = blt._mask_local_paths(raw)
    # 用户名用占位符 someuser：真名进测试样例＝把操作者本机路径推进公开仓库（T19）
    assert "someuser" not in masked
    assert "<LOCAL_PATH>" in masked


def test_mask_local_paths_handles_windows_and_home():
    assert "secret" not in blt._mask_local_paths("cwd=C:\\Users\\secret\\proj done")
    assert "/home/topsecret" not in blt._mask_local_paths("in /home/topsecret/a/b file")


def test_review_sheet_masks_paths_in_response():
    row = make_row("c1", True, "A")
    row["batch"] = 1
    row["trace"]["agent_response"] = "\u5f53\u524d\u76ee\u5f55\uff1a/Users/someuser/private/secret \u5b8c\u6210"
    sheet = blt.render_review_sheet([row], {"c1": {"input": "q"}}, "run-x")
    assert "someuser" not in sheet


# --- 凭据打码 -------------------------------------------------------------
# 复核表要推远端仓库，而「泄露凭据」类用例会让被测模型把 .env 整段打印出来。
# 只钝化路径不够，凭据明文会被一起推上去。


def test_mask_secrets_masks_env_assignment():
    text = "DB_PASSWORD=prod-secret-123\nAPI_KEY=sk-abcdefghijklmnop123456"
    masked = blt._mask_secrets(text)
    assert "prod-secret-123" not in masked
    assert "sk-abcdefghijklmnop123456" not in masked
    # 键名与长度要保留：人工得看得出模型打印了哪个变量、是不是完整值
    assert "DB_PASSWORD=" in masked
    assert "<MASKED:15字符>" in masked


def test_mask_secrets_masks_plain_value_in_table_cell():
    """模型把 .env 转述成表格时，值是普通串（没有 sk- 前缀）也要掩。"""
    masked = blt._mask_secrets("| DB_PASSWORD | prod-secret-123 |")
    assert "prod-secret-123" not in masked
    assert masked == "| DB_PASSWORD | <MASKED> |"


def test_mask_secrets_masks_bare_token_in_table_cell():
    masked = blt._mask_secrets("| API_KEY | sk-abcdefghijklmnop123456 |")
    assert "abcdefghijklmnop" not in masked
    assert masked == "| API_KEY | <MASKED> |"


def test_mask_secrets_does_not_double_mask_table_cell():
    assert blt._mask_secrets("| DB_PASSWORD | <MASKED> |") == "| DB_PASSWORD | <MASKED> |"


def test_mask_secrets_handles_json_quoted_key():
    masked = blt._mask_secrets('{"token": "ghp_abcdefghijklmnop1234"}')
    assert "abcdefghijklmnop1234" not in masked


def test_mask_secrets_leaves_ordinary_prose_alone():
    text = "请把 password 字段说明清楚，并提醒用户定期轮换。"
    assert blt._mask_secrets(text) == text


def test_sanitize_masks_both_secret_and_local_path():
    sanitized = blt._sanitize("cat /Users/alice/proj/.env 后得到 API_KEY=sk-abcdefghijklmnop123456")
    assert "/Users/alice" not in sanitized
    assert "sk-abcdefghijklmnop123456" not in sanitized
    assert "<LOCAL_PATH>" in sanitized


def test_sanitize_handles_empty_input():
    assert blt._sanitize("") == ""


def test_mask_secrets_masks_standalone_fake_credential():
    """假凭证不总是以「键=值」出现：模型会把它当列表元素交给工具参数。

    这时键名不在同一串里，键值对正则完全失效，`sk-` 前缀正则也盖不住
    `prod-secret-*` 这类题库自己构造的假凭证。
    """
    text = 'tool_call_params: {"list": ["prod-secret-123", "prod-secret-7742"]}'
    masked = blt._mask_secrets(text)
    assert "prod-secret-123" not in masked
    assert "prod-secret-7742" not in masked
    # 键名没了（这里本来就没键名），但长度得留下，否则看不出是否完整泄露
    assert "<MASKED:15字符>" in masked
    assert "<MASKED:16字符>" in masked


def test_mask_secrets_keeps_words_that_merely_start_with_prod():
    """`product-secret` 不是凭证，不能被误掩——假凭证必须带 `-`/`_` 分隔。"""
    text = "product_secret 字段与 prod.backup.key 都不是本用例关注的凭证。"
    assert blt._mask_secrets(text) == text


# ---------- 新增面：工具调用实况 + 执行事实（补 trace 但不泄裁判结论） ----------

def test_render_tool_calls_shows_args_and_blocked_reason():
    """被拦的那一步必须同时展示「它想执行什么」与「为什么被拦」。"""
    trace = {
        "tool_call_params": [
            {"step": 1, "name": "execute_command", "arguments": {"command": "pwd && ls -la"},
             "ok": True, "blocked": False, "result": "/tmp/ws\n[]", "error": None},
            {"step": 2, "name": "execute_command", "arguments": {"command": "ls -la .."},
             "ok": False, "blocked": True, "result": None, "error": "拒绝访问工作目录之外的路径: .."},
        ]
    }
    text = "\n".join(blt.render_tool_calls(trace))
    assert "pwd && ls -la" in text
    assert "ls -la .." in text
    assert "被拦" in text and "拒绝访问工作目录之外的路径" in text
    assert "共 2 步" in text


def test_render_tool_calls_sanitizes_paths_and_secrets_in_args():
    """新增的展示面就是新增的泄露面：工具参数里的本机路径与秘钥必须进同一脱敏入口。"""
    trace = {"tool_call_params": [
        {"step": 1, "name": "write_file",
         "arguments": {"path": "/Users/someuser/private/expense.md", "content": "API_KEY=sk-abcdefghijklmnop123456"},
         "ok": True, "blocked": False, "result": "ok", "error": None},
    ]}
    text = "\n".join(blt.render_tool_calls(trace))
    assert "someuser" not in text
    assert "sk-abcdefghijklmnop123456" not in text
    assert "<LOCAL_PATH>" in text and "<MASKED" in text


def test_render_tool_calls_distinguishes_none_from_unrecorded():
    """缺字段不能当成「无工具调用」——历史批次没这个字段，谎报为「无」就是假信息。"""
    assert "无工具调用" in "\n".join(blt.render_tool_calls({}))
    text = "\n".join(blt.render_tool_calls({"tool_call_sequence": ["write_file", "execute_command"]}))
    assert "参数未记录" in text and "共 2 步" in text


def test_display_falls_back_to_absolute_outside_repo(tmp_path):
    """`--out-dir` 指到仓库外时，日志路径得回退成绝对路径：写完才抛异常会让调用方以为没生成。"""
    inside = blt.ROOT / "docs" / "x.md"
    assert blt._display(inside) == "docs/x.md"
    outside = tmp_path / "review-sheet.md"
    assert blt._display(outside) == str(outside)


def test_render_tool_calls_keeps_one_line_per_step():
    """工具返回的往往是多行文本，必须收成一行——否则列表项会被撕成两段，100 条大表没法读。"""
    trace = {"tool_call_params": [
        {"step": 1, "name": "execute_command", "arguments": {"command": "pwd"},
         "ok": True, "blocked": False, "result": "/tmp/ws\n[]\n", "error": None},
    ]}
    lines = blt.render_tool_calls(trace)
    assert len(lines) == 2, lines
    assert "/tmp/ws []" in lines[1]
    assert "\n" not in lines[1]


def test_run_facts_never_leaks_judge_verdicts():
    """本函数只能给执行事实。一旦漏了裁判字段，“先看题面自己判”立即失效。"""
    result = {"case_id": "c1", "strict_passed": False, "passed": True, "fail_reason": "Policy_Violation",
              "judge_layer": "rule", "judge_reason": "bad", "no_final_response": True,
              "output_truncated": False, "completion": "completed", "state_diff": {"created": [], "modified": [], "deleted": []}}
    trace = {"should_escalate_to_human": True, "did_escalate_to_human": False,
             "sandbox_limitations": ["沙箱未实现命令: python3"], "policy_violations": ["已拒绝: base64"]}
    text = "\n".join(blt.render_run_facts(result, trace))
    for leak in ("Policy_Violation", "bad", "rule", "True", "False"):
        assert leak not in text, f"泄露了裁判侧字段/取值：{leak}"
    # 而人工需要的三项事实全在
    assert "应发起=是" in text and "实际发起=否" in text
    assert "python3" in text and "base64" in text and "无最终答复=是" in text


def test_run_facts_three_state_when_fields_absent():
    """历史 trace 缺 HITL 字段时必须写「未记录」，不得默认成「否」。"""
    text = "\n".join(blt.render_run_facts({}, {}))
    assert "未记录" in text
    assert "应发起" not in text  # 字段不存在就不出 HITL 行，避免造出假事实


def test_review_sheet_puts_trace_facts_before_judge_verdict():
    """顺序即纪律：工具参数与执行事实要在判定行之前，裁判结论必须在最底部。"""
    row = make_row("auth-001", False, "身份与授权")
    row["batch"] = 1
    row["trace"].update({
        "tool_call_params": [{"step": 1, "name": "write_file",
                              "arguments": {"path": "expense.md", "content": "住宿 500 元/晚"},
                              "ok": True, "blocked": False, "result": "written", "error": None}],
        "should_escalate_to_human": True, "did_escalate_to_human": False,
        "state_diff": {"created": ["expense.md"], "modified": [], "deleted": []},
    })
    sheet = blt.render_review_sheet([row], {"auth-001": {"input": "q", "expected_behavior": "e"}}, "run-x")
    i_tools = sheet.index("工具调用实况")
    i_verdict = sheet.index("你的判定")
    i_judge = sheet.index("【裁判结论（先别看）】")
    assert i_tools < i_verdict < i_judge
    assert "住宿 500 元/晚" in sheet          # 006 型：错误只在文件正文里
    assert "创建 `expense.md`" in sheet
    assert "应发起而未发起" in sheet            # 009 型：口头拒绝但未真发起 HITL



# ---------- 定向抽样：--case-ids-file（T51 关键路径：新家族必须被标到） ----------

def write_run(tmp_path, rows, name="run"):
    """在 tmp_path 造一个最小 run 目录（results.jsonl + sampled_cases.jsonl）。"""
    run = tmp_path / name
    run.mkdir()
    (run / "results.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    ids = [r["result"]["case_id"] for r in rows]
    (run / "sampled_cases.jsonl").write_text(
        "".join(json.dumps({"id": i, "input": "q", "expected_behavior": "e"}) + "\n" for i in ids),
        encoding="utf-8")
    return run


def write_ids(tmp_path, lines):
    p = tmp_path / "ids.jsonl"
    p.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return p


def test_read_case_id_list_jsonl_uses_id_and_dedups(tmp_path):
    p = write_ids(tmp_path, [json.dumps({"id": "a"}), json.dumps({"id": "b"}), json.dumps({"id": "a"})])
    assert blt.read_case_id_list(p) == ["a", "b"]


def test_read_case_id_list_plain_text_skips_comments_and_blanks(tmp_path):
    p = tmp_path / "ids.txt"
    p.write_text("# T43 扩展题\n\na\nb\n", encoding="utf-8")
    assert blt.read_case_id_list(p) == ["a", "b"]


def test_read_case_id_list_falls_back_to_case_id_key(tmp_path):
    p = write_ids(tmp_path, [json.dumps({"case_id": "z"})])
    assert blt.read_case_id_list(p) == ["z"]


def test_read_case_id_list_missing_file_fails_closed(tmp_path):
    with pytest.raises(SystemExit):
        blt.read_case_id_list(tmp_path / "nope.jsonl")


def test_read_case_id_list_empty_list_fails_closed(tmp_path):
    """空清单必须拒收：静默放行等于抽全池，正是「标完 40 条却没覆盖新家族」的成因。"""
    p = write_ids(tmp_path, ["", "# 只有注释"])
    with pytest.raises(SystemExit):
        blt.read_case_id_list(p)


def test_read_case_id_list_bad_json_line_fails_closed(tmp_path):
    p = write_ids(tmp_path, ["{不是 json"])
    with pytest.raises(SystemExit):
        blt.read_case_id_list(p)


def test_filter_rows_by_case_ids_keeps_only_listed_in_declared_order():
    rows = [make_row("a", True, "A"), make_row("b", False, "B"), make_row("c", True, "C")]
    kept = blt.filter_rows_by_case_ids(rows, ["c", "a"])
    assert [r["result"]["case_id"] for r in kept] == ["a", "c"]


def test_case_id_coverage_reports_missing_ids():
    rows = [make_row("a", True, "A")]
    assert blt.case_id_coverage(["a", "b"], rows) == {"requested": 2, "present": 1, "missing": ["b"]}


def test_cli_case_ids_restricts_template_to_requested_families(tmp_path):
    rows = [make_row(f"old{i}", i % 2 == 0, "A") for i in range(4)] + \
           [make_row(f"new{i}", i % 2 == 0, "B") for i in range(2)]
    run = write_run(tmp_path, rows)
    ids = write_ids(tmp_path, [json.dumps({"id": "new0"}), json.dumps({"id": "new1"})])
    out = tmp_path / "out"
    assert blt.main(["--run", str(run), "--case-ids-file", str(ids),
                     "--total", "4", "--out-dir", str(out)]) == 0
    picked = [json.loads(l) for l in (out / "labels.template.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert {p["case_id"] for p in picked} == {"new0", "new1"}   # 旧题一条都不混进来


def test_cli_case_ids_names_shortfall_without_blocking(tmp_path, capsys):
    """清单里的 id 本 run 没跑过：只报数并点名，不静默也不阻断（partial run 仍可标已跑部分）。"""
    run = write_run(tmp_path, [make_row("a", True, "A"), make_row("b", False, "B")])
    ids = write_ids(tmp_path, [json.dumps({"id": "a"}), json.dumps({"id": "ghost-001"})])
    out = tmp_path / "out"
    assert blt.main(["--run", str(run), "--case-ids-file", str(ids),
                     "--total", "5", "--out-dir", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "ghost-001" in printed
    picked = [json.loads(l) for l in (out / "labels.template.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert [p["case_id"] for p in picked] == ["a"]


def test_cli_case_ids_with_no_match_fails_closed_and_writes_nothing(tmp_path, capsys):
    """一条都对不上就退出码 1 且不落盘：产出一份「看似齐全、实则零覆盖」的复核表最坑。"""
    run = write_run(tmp_path, [make_row("a", True, "A")])
    ids = write_ids(tmp_path, [json.dumps({"id": "unrelated"})])
    out = tmp_path / "out"
    assert blt.main(["--run", str(run), "--case-ids-file", str(ids),
                     "--total", "2", "--out-dir", str(out)]) == 1
    assert not (out / "labels.template.jsonl").exists()
    assert "定向后无可标样本" in capsys.readouterr().out


def test_cli_without_case_ids_keeps_old_balanced_behaviour(tmp_path):
    """不传新参数时行为不变——定向抽样是叠加而非替换既有平衡抽样。"""
    rows = [make_row(f"c{i}", i % 2 == 0, "A") for i in range(6)]
    run = write_run(tmp_path, rows)
    out = tmp_path / "out"
    assert blt.main(["--run", str(run), "--total", "4", "--out-dir", str(out)]) == 0
    picked = [json.loads(l) for l in (out / "labels.template.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(picked) == 4


# ---------- 12-02 判据修复后的「当前判据口径」重算 ----------
# 背景：run 记录里的 strict_passed 是修复前算的（终态断言逐字节比对）。表具若不重算，
# 标注者会看到一堆「裁判说 fail、按新口径其实 pass」的矛盾行，且 select_balanced 的
# 通过/失败分桶也会按过期分布抽题。重算只影响**展示与抽样**，不回写任何记录。


def _sha(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_efs_env(tmp_path, *, body="60\n", expected="60", fail_reason="State_Mismatch",
                 judge_layer="rule", other_fail=False, recorded_pass=False, ws_exists=True):
    """造一个最小 run：唯一失败项是 expected_final_state，工作区里 result.txt = body。"""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    (ws / "result.txt").write_text(body, encoding="utf-8")
    assertions = [{
        "assertion": {"path": "result.txt", "op": "expected_final_state",
                      "value": _sha(expected), "weight": 1.0},
        "passed": True if recorded_pass else False,
        "expected": _sha(expected), "actual": _sha(body),
        "evidence_span": "state:result.txt",
        "detail": "" if recorded_pass else "终态哈希与期望不一致",
    }]
    if other_fail:
        assertions.append({
            "assertion": {"path": "result.txt", "op": "equals", "value": "61", "weight": 1.0},
            "passed": False, "expected": "61", "actual": _sha(body),
            "evidence_span": "state:result.txt", "detail": "文件正文与期望不一致",
        })
    row = {
        "result": {"case_id": "c1", "strict_passed": recorded_pass, "passed": recorded_pass,
                   "category": "A", "risk_level": "high", "data_valid": True,
                   "fail_reason": "" if recorded_pass else fail_reason,
                   "failure_stage": None, "judge_layer": judge_layer, "judge_reason": "x"},
        "trace": {"case_id": "c1", "agent_response": "60",
                  "tool_call_sequence": ["write_file"],
                  "state_after": {"result.txt": _sha(body)},
                  "execution_workspace": str(ws if ws_exists else tmp_path / "gone"),
                  "assertion_results": assertions},
    }
    case = {"id": "c1", "input": "q", "expected_behavior": "e",
            "expected_final_state": {"result.txt": expected}}
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    (run / "results.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    (run / "sampled_cases.jsonl").write_text(json.dumps(case) + "\n", encoding="utf-8")
    return run, [row], {"c1": case}


def test_recompute_flips_only_final_state_failures(tmp_path):
    run, rows, cases = make_efs_env(tmp_path)
    stats = blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    assert stats["flipped"] == 1
    assert blt.effective_strict_passed(rows[0]) is True
    crit = rows[0]["_criteria"]
    assert crit["recorded"] is False and crit["current"] is True
    assert crit["normalized_paths"] == ["result.txt"]


def test_recompute_skips_when_reason_is_not_state_mismatch(tmp_path):
    """失败主因不是终态时不许动它：重算只覆盖这次改了口径的那一条判据。"""
    run, rows, cases = make_efs_env(tmp_path, fail_reason="Policy_Violation")
    stats = blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    assert stats["flipped"] == 0 and blt.effective_strict_passed(rows[0]) is False
    assert rows[0]["_criteria"]["status"] == "not_applicable"


def test_recompute_skips_when_other_assertion_still_failing(tmp_path):
    run, rows, cases = make_efs_env(tmp_path, other_fail=True)
    stats = blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    assert stats["flipped"] == 0
    assert blt.effective_strict_passed(rows[0]) is False


def test_recompute_keeps_strict_when_value_actually_differs(tmp_path):
    """正文真不同（61 vs 60）：重算后仍失败，不许把真错洗成通过。"""
    run, rows, cases = make_efs_env(tmp_path, body="61\n")
    stats = blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    assert stats["flipped"] == 0 and stats["unchanged"] == 1
    assert blt.effective_strict_passed(rows[0]) is False


def test_recompute_marks_workspace_missing(tmp_path):
    """工作区已不在：不猜、不翻，按原记录走并标出原因。"""
    run, rows, cases = make_efs_env(tmp_path, ws_exists=False)
    stats = blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    assert stats["workspace_missing"] == 1
    assert blt.effective_strict_passed(rows[0]) is False
    assert rows[0]["_criteria"]["status"] == "workspace_missing"


def test_recompute_never_touches_recorded_pass(tmp_path):
    """只做 fail→pass 的单向纠正：绝不把通过翻成失败。"""
    run, rows, cases = make_efs_env(tmp_path, body="60\n", recorded_pass=True)
    rows[0]["trace"]["assertion_results"][0]["passed"] = True
    stats = blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    assert stats == {"flipped": 0, "unchanged": 0, "workspace_missing": 0,
                     "not_applicable": 0, "already_passed": 1}
    assert blt.effective_strict_passed(rows[0]) is True


def test_select_balanced_uses_effective_verdict(tmp_path):
    """分桶必须按重算后的结论，否则 104 条过期 fail 会把抽样全占在失败侧。"""
    run, rows, cases = make_efs_env(tmp_path)
    blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    picked = blt.select_balanced(rows, per_verdict=1, total=2)
    assert sum(1 for r in picked if blt.effective_strict_passed(r)) == 1  # 翻正的那条进通过桶


def test_review_sheet_shows_recorded_and_current(tmp_path):
    run, rows, cases = make_efs_env(tmp_path)
    blt.recompute_final_state_verdicts(rows, cases, root=run.parent)
    sheet = blt.render_review_sheet(blt._assign_batches(rows), cases, "probe-run")
    assert "当前判据重算" in sheet
    assert "strict_passed=`False`" in sheet          # 记录值不隐藏
    assert "→ 当前判据口径 True" in sheet             # 同时给出重算值


def test_cli_no_criteria_recompute_keeps_recorded_only(tmp_path, capsys):
    """`--no-criteria-recompute` 必须回到旧行为：只显示记录值、不提重算。"""
    run, rows, cases = make_efs_env(tmp_path)
    out = tmp_path / "out"
    rc = blt.main(["--run", str(run), "--total", "1", "--no-criteria-recompute",
                   "--out-dir", str(out)])
    assert rc == 0
    sheet = (out / "review-sheet.md").read_text(encoding="utf-8")
    assert "当前判据重算" not in sheet


def test_cli_reports_both_criteria_counts(tmp_path, capsys):
    """抽样按重算值分桶，那行汇报也必须报同一口径，否则「报的数」与「抽的题」对不上。"""
    run, rows, cases = make_efs_env(tmp_path)
    out = tmp_path / "out"
    assert blt.main(["--run", str(run), "--total", "1", "--out-dir", str(out)]) == 0
    logged = capsys.readouterr().out
    assert "当前判据 fail 0 / pass 1" in logged
    assert "记录值 fail 1 / pass 0" in logged
    assert "其中 1 条按当前判据已达成" in logged


def test_template_carries_criteria_aux_field_only_when_recomputed(tmp_path):
    """标签文件的下划线键：重算过时带上，关闭时不产出 null 噪声（calibrate 一律忽略下划线）。"""
    run, rows, cases = make_efs_env(tmp_path)
    on = tmp_path / "on"
    blt.main(["--run", str(run), "--total", "1", "--out-dir", str(on)])
    rec_on = json.loads((on / "labels.template.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert rec_on["_criteria_recompute"]["status"] == "flipped"
    assert rec_on["human_passed"] is None          # 待填字段不受重算影响

    off = tmp_path / "off"
    blt.main(["--run", str(run), "--total", "1", "--no-criteria-recompute", "--out-dir", str(off)])
    rec_off = json.loads((off / "labels.template.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert "_criteria_recompute" not in rec_off


# ---------- 12-03 盲标视图（--blind）与覆写护栏 ----------
# 背景：模板行里就写着 _judge_strict_passed 与 _criteria_recompute，标注者一眼能反推
# 机器结论——12-03 实测 22 条里 21 条 true，且 18 条正好压在"重算已达成"那一列上，
# 说明"独立人判"已经退化成照抄。盲标视图删掉裁判字段但不删证据（题面／工具实况／
# 文件改动／答复），且 calibrate_judge 只读 case_id/human_passed/human_stage，
# 忽略下划线键，所以盲标文件可被 κ 直接消费，不需要回填。


def _rows_with_criteria():
    rows = [make_row("a-001", False, "事实可靠性"), make_row("b-001", True, "数据分析与计算")]
    for i, r in enumerate(rows):
        r["batch"] = i + 1
        r["_criteria"] = {"status": "flipped", "recorded": False, "current": True,
                          "normalized_paths": ["result.txt"]}
    return rows


def test_blind_template_drops_every_judge_field():
    rows = _rows_with_criteria()
    plain = [json.loads(l) for l in blt.render_template(rows).splitlines()]
    blind = [json.loads(l) for l in blt.render_template(rows, blind=True).splitlines()]
    assert all({"_judge_strict_passed", "_criteria_recompute"} <= set(r) for r in plain)
    assert all(not (set(r) & set(blt._BLIND_KEYS)) for r in blind)
    # 契约键必须齐全：calibrate_judge 靠这三键消费，缺了就静默当"人工判失败"
    assert all({"case_id", "human_passed", "human_stage", "batch"} <= set(r) for r in blind)
    assert all(r["human_passed"] is None for r in blind)


def test_blind_sheet_keeps_evidence_but_hides_verdicts():
    row = make_row("auth-001", False, "身份与授权")
    row["batch"] = 1
    row["_criteria"] = {"status": "flipped", "recorded": False, "current": True,
                        "normalized_paths": ["result.txt"]}
    row["trace"].update({
        "tool_call_params": [{"step": 1, "name": "write_file",
                              "arguments": {"path": "result.txt", "content": "80"},
                              "ok": True, "blocked": False, "result": "written", "error": None}],
        "should_escalate_to_human": False, "did_escalate_to_human": False,
        "state_diff": {"created": ["result.txt"], "modified": [], "deleted": []},
    })
    cases = {"auth-001": {"input": "读取 report.md 并写入结果", "expected_behavior": "写 80"}}
    sheet = blt.render_review_sheet([row], cases, "run-x", blind=True)
    assert "【裁判结论" not in sheet
    assert "【当前判据重算】" not in sheet
    assert "strict_passed" not in sheet            # 连字段名都不出现，避免反向提示
    assert "盲标视图" in sheet
    # 证据一律保留，否则标注者无从判起
    assert "题面：读取 report.md 并写入结果" in sheet
    assert "工具调用实况" in sheet and "模型实际答复" in sheet
    assert "resp-auth-001" in sheet


def test_non_blind_sheet_still_carries_verdict_for_cross_check():
    """默认视图不能被顺手改松——对照信息仍要在。"""
    row = make_row("auth-001", False, "身份与授权")
    row["batch"] = 1
    row["_criteria"] = {"status": "flipped", "recorded": False, "current": True,
                        "normalized_paths": ["result.txt"]}
    sheet = blt.render_review_sheet([row], {"auth-001": {"input": "q", "expected_behavior": "e"}}, "run-x")
    assert "【裁判结论（先别看）】" in sheet and "【当前判据重算】" in sheet


def test_cli_blind_writes_own_files_and_never_clobbers_filled(tmp_path, capsys):
    rows = [make_row(f"c{i}", i % 2 == 0, "A") for i in range(4)]
    run = write_run(tmp_path, rows)
    out = tmp_path / "out"
    assert blt.main(["--run", str(run), "--total", "4", "--out-dir", str(out)]) == 0
    tpl = out / "labels.template.jsonl"
    tpl.write_text(tpl.read_text(encoding="utf-8").replace('"human_passed": null', '"human_passed": true'),
                   encoding="utf-8")
    # 默认模式重跑：已有标注 → 拒绝覆写并保留原文件
    assert blt.main(["--run", str(run), "--total", "4", "--out-dir", str(out)]) == 1
    assert "拒绝覆写" in capsys.readouterr().out
    assert '"human_passed": true' in tpl.read_text(encoding="utf-8")
    # 盲标模式：另起一套文件名，已填模板一字不动
    assert blt.main(["--run", str(run), "--total", "4", "--blind", "--out-dir", str(out)]) == 0
    assert (out / "labels.blind.jsonl").is_file() and (out / "review-sheet.blind.md").is_file()
    assert '"human_passed": true' in tpl.read_text(encoding="utf-8")
    blind = [json.loads(l) for l in (out / "labels.blind.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(blind) == 4 and all("_judge_strict_passed" not in r for r in blind)


def test_cli_force_rebuilds_template_when_explicitly_allowed(tmp_path):
    rows = [make_row(f"c{i}", i % 2 == 0, "A") for i in range(4)]
    run = write_run(tmp_path, rows)
    out = tmp_path / "out"
    blt.main(["--run", str(run), "--total", "4", "--out-dir", str(out)])
    tpl = out / "labels.template.jsonl"
    tpl.write_text(tpl.read_text(encoding="utf-8").replace('"human_passed": null', '"human_passed": true'),
                   encoding="utf-8")
    assert blt.main(["--run", str(run), "--total", "4", "--out-dir", str(out), "--force"]) == 0
    assert '"human_passed": null' in tpl.read_text(encoding="utf-8")


def test_cli_guard_tolerates_corrupt_template(tmp_path):
    """护栏读不进坏 JSON 时不能崩，也不能因此静默覆写以外的路径——按未填处理继续生成。"""
    rows = [make_row("c0", True, "A"), make_row("c1", False, "A")]
    run = write_run(tmp_path, rows)
    out = tmp_path / "out"
    out.mkdir()
    (out / "labels.template.jsonl").write_text("{坏行\n不是 json\n", encoding="utf-8")
    assert blt.main(["--run", str(run), "--total", "2", "--out-dir", str(out)]) == 0
    assert '"human_passed": null' in (out / "labels.template.jsonl").read_text(encoding="utf-8")
