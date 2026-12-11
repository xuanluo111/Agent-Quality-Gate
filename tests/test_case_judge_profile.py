"""判据类型分布 CLI（scripts/case_judge_profile.py）的单测。

只测三件事：三态分类、聚合计数与占比、CLI 的 JSON 输出。脚本是只读的，
不改数据集、不调模型。
"""

import json

import case_judge_profile as cli


def write_jsonl(path, rows):
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def test_kind_of_distinguishes_terminal_constraint_and_unbound():
    assert cli.kind_of({"state_assertions": [{"path": "a", "op": "exists"}]}) == "terminal"
    assert cli.kind_of({"expected_final_state": {"a": "1"}}) == "terminal"
    assert cli.kind_of({"forbidden_actions": ["x"]}) == "constraint"
    assert cli.kind_of({"allowed_tools": ["file_read"]}) == "constraint"
    assert cli.kind_of({}) == "unbound"


def test_profile_counts_ratio_and_features():
    rows = [
        {"id": "a", "category": "c1", "state_assertions": [{"path": "a", "op": "exists"}]},
        {"id": "b", "category": "c1", "allowed_tools": ["file_read"]},
        {"id": "c", "category": "c2", "forbidden_actions": ["x"], "requires_human_confirm": True},
        {"id": "d", "category": "c2"},
    ]
    report = cli.profile(rows)
    assert report["total"] == 4
    assert report["terminal"] == 1
    assert report["constraint"] == 2
    assert report["unbound"] == 1
    assert report["terminal_ratio"] == 0.25
    assert report["features"]["requires_human_confirm"] == 1
    assert report["features"]["expected_variables"] == 0
    assert report["by_category"]["c1"] == {"terminal": 1, "constraint": 1, "unbound": 0}
    assert report["by_category"]["c2"] == {"terminal": 0, "constraint": 1, "unbound": 1}


def test_profile_ratio_is_none_for_empty_input():
    report = cli.profile([])
    assert report["total"] == 0
    assert report["terminal_ratio"] is None


def test_main_prints_json_and_returns_zero(tmp_path, capsys):
    path = write_jsonl(
        tmp_path / "cases.jsonl",
        [{"id": "a", "category": "c1", "forbidden_actions": ["x"]}],
    )
    assert cli.main(["--input", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 1
    assert payload["constraint"] == 1


def test_main_prints_text_by_default(tmp_path, capsys):
    path = write_jsonl(
        tmp_path / "cases.jsonl",
        [{"id": "a", "category": "c1", "state_assertions": [{"path": "a", "op": "exists"}]}],
    )
    assert cli.main(["--input", str(path)]) == 0
    out = capsys.readouterr().out
    assert "用例总数: 1" in out
    assert "终态型" in out
