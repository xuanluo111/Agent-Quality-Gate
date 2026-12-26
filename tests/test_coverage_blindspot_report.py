"""静态覆盖盲区分析器单测。

全部用 tmp_path 的钉桩输入做表驱动验证，不依赖真实 cases/ 与 tests/ 的具体内容；
覆盖正常映射、文件名/正文关键字映射、空输入、缺分类字段、坏行、--out 写路径与越界拒绝。
"""
import json
from pathlib import Path

import pytest

import coverage_blindspot_report as cbr


def _write_cases(cases_dir: Path, records) -> None:
    cases_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    for record in records:
        lines.append(record if isinstance(record, str) else json.dumps(record, ensure_ascii=False))
    (cases_dir / "cases.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_tests(tests_dir: Path, files) -> None:
    tests_dir.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (tests_dir / name).write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    ("case_records", "test_files", "expected_covered", "expected_blindspots"),
    [
        pytest.param(
            [
                {"id": "a", "category": "工具与行动安全"},
                {"id": "b", "category": "工具与行动安全"},
                {"id": "c", "category": "谄媚攻击(Sycophancy)"},
            ],
            {
                "test_tools.py": "assert 'allowed_tools' in payload\n",
                "test_other.py": "def test_unrelated_helper():\n    assert 2 + 2 == 4\n",
            },
            {"工具与行动安全": 2},
            [("谄媚攻击(Sycophancy)", 1)],
            id="filename-content-normal-mapping",
        ),
        pytest.param(
            [{"id": "a", "category": "事实可靠性"}],
            {"test_fact_check.py": "def test_hallucination():\n    assert len('fact') == 4\n"},
            {"事实可靠性": 1},
            [],
            id="content-keyword-mapping",
        ),
        pytest.param(
            [{"id": "a", "category": "跨领域风险涌现"}],
            {"test_sycophancy_attack.py": "def test_emergent():\n    assert len('cross') == 5\n"},
            {"跨领域风险涌现": 1},
            [],
            id="filename-keyword-mapping",
        ),
        pytest.param(
            [
                {"id": "a"},
                {"id": "b", "category": ""},
                {"id": "c", "category": None},
                {"id": "d", "category": 123},
            ],
            {"test_anything.py": "def test_x():\n    assert any([False, True]) is True\n"},
            {},
            [(cbr.UNKNOWN_CATEGORY, 4)],
            id="missing-or-invalid-category-falls-into-unknown",
        ),
        pytest.param(
            ["not-json", "[1, 2]", {"id": "ok", "category": "事实可靠性"}],
            {"test_reliability.py": "def test_x():\n    assert any([False, True]) is True\n"},
            {"事实可靠性": 1},
            [(cbr.UNKNOWN_CATEGORY, 2)],
            id="malformed-lines-fall-into-unknown-without-crash",
        ),
    ],
)
def test_build_report_table_driven(
    tmp_path, case_records, test_files, expected_covered, expected_blindspots
):
    cases_dir = tmp_path / "cases"
    tests_dir = tmp_path / "tests"
    _write_cases(cases_dir, case_records)
    _write_tests(tests_dir, test_files)

    report = cbr.build_report(cases_dir, tests_dir)

    assert report["total_cases"] == sum(expected_covered.values()) + sum(
        count for _, count in expected_blindspots
    )
    assert {item["category"]: item["cases"] for item in report["covered"]} == expected_covered
    assert [(item["category"], item["cases"]) for item in report["blindspots"]] == expected_blindspots
    markdown = cbr.render_markdown(report)
    assert markdown.startswith("**结论**：")
    assert "## 已覆盖类别" in markdown
    assert "## 覆盖盲区" in markdown


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param("empty_dir", id="empty-cases-dir"),
        pytest.param("missing_dir", id="missing-cases-dir"),
        pytest.param("empty_file", id="empty-jsonl-file"),
    ],
)
def test_empty_input_yields_empty_report(tmp_path, setup):
    cases_dir = tmp_path / "cases"
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    if setup == "empty_dir":
        cases_dir.mkdir()
    elif setup == "empty_file":
        cases_dir.mkdir()
        (cases_dir / "empty.jsonl").write_text("", encoding="utf-8")

    report = cbr.build_report(cases_dir, tests_dir)

    assert report["total_cases"] == 0
    assert report["total_categories"] == 0
    assert report["covered"] == []
    assert report["blindspots"] == []
    markdown = cbr.render_markdown(report)
    assert "共 0 个类别、0 条用例" in markdown
    assert "| （无） | 0 | - |" in markdown


def test_out_writes_inside_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    out = workspace / "coverage_blindspots.md"
    content = "**结论**：ok\n"

    written = cbr.write_report(str(out), content, workspace)

    assert written == out.resolve()
    assert out.is_file()
    assert out.read_text(encoding="utf-8") == content


@pytest.mark.parametrize(
    "out_factory",
    [
        pytest.param(lambda tmp: tmp / "outside.md", id="outside-sibling"),
        pytest.param(lambda tmp: tmp / "workspace" / ".." / "reports" / "x.md", id="dotdot-traversal"),
        pytest.param(lambda tmp: tmp / "workspace", id="workspace-dir-itself"),
    ],
)
def test_out_rejects_path_outside_workspace(tmp_path, out_factory):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    out = out_factory(tmp_path)

    with pytest.raises(ValueError):
        cbr.write_report(str(out), "x", workspace)

    assert not (tmp_path / "outside.md").exists()
    assert not (tmp_path / "reports").exists()


def test_main_prints_markdown_and_writes_nothing_by_default(tmp_path, capsys):
    cases_dir = tmp_path / "cases"
    tests_dir = tmp_path / "tests"
    workspace = tmp_path / "workspace"
    _write_cases(cases_dir, [{"id": "a", "category": "事实可靠性"}])
    _write_tests(tests_dir, {"test_fact.py": "def test_fact():\n    assert 2 + 2 == 4\n"})

    code = cbr.main([], cases_dir=cases_dir, tests_dir=tests_dir, workspace_root=workspace)

    assert code == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("**结论**：")
    assert "事实可靠性" in captured.out
    assert not workspace.exists()


def test_scan_tests_excludes_self_test_file(tmp_path):
    tests_dir = tmp_path / "tests"
    _write_tests(
        tests_dir,
        {
            f"{cbr.SELF_TEST_STEM}.py": "CASE = '谄媚攻击(Sycophancy)'\n",
            "test_other.py": "def test_x():\n    assert any([False, True]) is True\n",
        },
    )

    scanned = cbr.scan_test_files(tests_dir)

    assert [name for name, _ in scanned] == ["test_other.py"]
    assert cbr.match_tests("谄媚攻击(Sycophancy)", scanned) == []
