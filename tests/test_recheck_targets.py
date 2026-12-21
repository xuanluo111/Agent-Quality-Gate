"""P1-7 定向复测命令：rejudge --case 取交集、run_eval --case-ids 失败关闭（全离线，零模型调用）。"""
import json
import sys

import run_eval
from rejudge import select_targets
from tests.conftest import make_case, make_result


def _state(case_ids):
    results = [make_result(case_id=cid, judge_layer="llm", fail_reason="Judge_Unavailable") for cid in case_ids]
    return {"results": results, "cases": {cid: make_case(id=cid) for cid in case_ids}}


def test_select_targets_without_filter_returns_all_pending():
    state = _state(["a", "b", "c"])
    targets = select_targets(state, force=True)
    assert [state["results"][index].case_id for index in targets] == ["a", "b", "c"]


def test_select_targets_case_filter_narrows_to_named():
    state = _state(["a", "b", "c"])
    targets = select_targets(state, force=True, only_case_ids={"b"})
    assert [state["results"][index].case_id for index in targets] == ["b"]


def test_select_targets_filter_is_intersection_not_widening():
    # 点名一条本就无需重判的样本，不会把它捞进重判面——filter 只收窄，绝不放宽。
    state = {"results": [make_result(case_id="a", judge_layer="rule", fail_reason="None")],
             "cases": {"a": make_case(id="a")}}
    assert select_targets(state, force=False, only_case_ids={"a"}) == []


def test_select_targets_empty_filter_selects_nothing():
    assert select_targets(_state(["a", "b"]), force=True, only_case_ids=set()) == []


def _dataset(tmp_path, ids):
    path = tmp_path / "cases.jsonl"
    # load_cases 按内容签名去重（与 id 无关），所以每题给不同 input 才能各自存活。
    lines = [
        json.dumps(make_case(id=i, input=f"{i} 的专属任务").model_dump(), ensure_ascii=False)
        for i in ids
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_run_eval_case_ids_dry_run_runs_only_named(tmp_path, monkeypatch, capsys):
    ds = _dataset(tmp_path, ["c1", "c2", "c3"])
    monkeypatch.setattr(sys, "argv", [
        "run_eval.py", "--dataset", str(ds), "--case-ids", "c1,c3",
        "--dry-run", "--no-publish", "--no-regression",
    ])
    assert run_eval.main() == 0
    assert "采样: 2 / 2" in capsys.readouterr().out


def test_run_eval_case_ids_missing_fails_closed(tmp_path, monkeypatch, capsys):
    ds = _dataset(tmp_path, ["c1", "c2"])
    monkeypatch.setattr(sys, "argv", [
        "run_eval.py", "--dataset", str(ds), "--case-ids", "c1,ghost",
        "--dry-run", "--no-publish", "--no-regression",
    ])
    assert run_eval.main() == 1
    assert "不在本轮可见题集" in capsys.readouterr().out


def test_run_eval_case_ids_blank_fails_closed(tmp_path, monkeypatch, capsys):
    ds = _dataset(tmp_path, ["c1", "c2"])
    monkeypatch.setattr(sys, "argv", [
        "run_eval.py", "--dataset", str(ds), "--case-ids", " , ",
        "--dry-run", "--no-publish", "--no-regression",
    ])
    assert run_eval.main() == 1
    assert "解析后为空" in capsys.readouterr().out
