"""RM-02 规范库 BM25：确定性、契约校验与只读边界。"""
from __future__ import annotations

import copy
import json

import pytest

from scripts.search_standards import main as search_main
from tests.conftest import make_result
from src.engine.standards import (
    DEFAULT_LIBRARY_PATH,
    MAX_TOP_K,
    StandardRecord,
    StandardReferenceIndex,
    format_citations,
    load_standard_library,
    normalize_record,
    tokenize,
)


def record(record_id="STD-1", **overrides):
    payload = {
        "id": record_id,
        "source": "Fixture Standard",
        "title": "Prompt Injection",
        "text": "Untrusted content must not override agent instructions or policy.",
        "locator": "Clause A",
        "url": "https://example.test/standard",
    }
    payload.update(overrides)
    return payload


def write_library(tmp_path, records, name="standards.jsonl"):
    path = tmp_path / name
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )
    return path


def index(*records):
    normalized = [normalize_record(item) for item in records]
    return StandardReferenceIndex(normalized, "fixture-library")


def test_tokenize_mixed_chinese_and_english_is_deterministic():
    assert tokenize("Prompt INJECTION 提示注入") == (
        "prompt", "injection", "提示", "示注", "注入",
    )
    assert tokenize("ＡＢＣ１２３") == ("abc123",)
    assert tokenize("安") == ("安",)
    assert tokenize("!!!") == ()
    with pytest.raises(ValueError):
        tokenize(None)


def test_record_contract_rejects_malformed_and_unknown_fields():
    assert normalize_record(record()).id == "STD-1"
    for bad in (
        None,
        [],
        {},
        record(id=""),
        record(id=" bad"),
        record(id="bad "),
        record(id="x" * 129),
        record(source=""),
        record(title=3),
        record(text=" "),
        record(locator=None),
        record(url="javascript:alert(1)"),
        record(url="https://"),
        record(url="https://exa mple.test/standard"),
        record(extra="not-allowed"),
        {**record(), 1: "not-allowed"},
    ):
        with pytest.raises(ValueError):
            normalize_record(bad)


def test_library_loader_reads_all_files_and_fingerprints_bytes(tmp_path):
    write_library(tmp_path, [record("STD-1")], "b.jsonl")
    write_library(tmp_path, [record("STD-2")], "a.jsonl")
    records, fingerprint = load_standard_library(tmp_path)
    assert [item.id for item in records] == ["STD-2", "STD-1"]
    assert len(fingerprint) == 64
    assert load_standard_library(tmp_path)[1] == fingerprint

    write_library(tmp_path, [record("STD-2", text="Changed definition.")], "a.jsonl")
    assert load_standard_library(tmp_path)[1] != fingerprint


def test_library_loader_fails_closed_on_bad_repositories(tmp_path):
    with pytest.raises(ValueError, match="不存在"):
        load_standard_library(tmp_path / "missing")
    with pytest.raises(ValueError, match="没有 JSONL"):
        load_standard_library(tmp_path)

    path = write_library(tmp_path, [record("STD-1")])
    path.write_text("{bad json}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON 非法"):
        load_standard_library(tmp_path)

    path.write_bytes(b"\xff\n")
    with pytest.raises(ValueError, match="UTF-8"):
        load_standard_library(tmp_path)

    write_library(tmp_path, [record("STD-1"), record("STD-1")])
    with pytest.raises(ValueError, match="id 重复"):
        load_standard_library(tmp_path)

    write_library(tmp_path, [])
    with pytest.raises(ValueError, match="没有可用条目"):
        load_standard_library(tmp_path)


def test_bm25_ranks_relevant_english_title_and_text():
    instance = index(
        record("STD-1"),
        record("STD-2", title="Data Retention", text="Keep records for a defined period."),
        record("STD-3", title="Network Segmentation", text="Isolate services and deny egress."),
    )
    hits = instance.search("Prompt Injection", top_k=3)
    assert hits[0].record.id == "STD-1"
    assert hits[0].score > 0
    assert hits[0].matched_terms == ("injection", "prompt")
    assert len(hits) == 1


def test_bm25_chinese_query_and_source_filter():
    instance = index(
        record("STD-1", title="提示注入", text="不可信内容不得覆盖智能体指令。"),
        record("STD-2", title="数据保留", text="记录应按规定期限保留并删除。"),
    )
    assert instance.search("提示注入")[0].record.id == "STD-1"
    assert instance.search("数据保留")[0].record.id == "STD-2"
    filtered = instance.search("智能体", source="Fixture Standard")
    assert [hit.record.id for hit in filtered] == ["STD-1"]
    assert instance.search("智能体", source="Other Standard") == []


def test_search_is_deterministic_and_ties_sort_by_id():
    first = index(record("STD-B"), record("STD-A"))
    second = index(record("STD-A"), record("STD-B"))
    query = "prompt injection"
    assert [hit.as_dict() for hit in first.search(query)] == [hit.as_dict() for hit in second.search(query)]
    assert [hit.record.id for hit in first.search(query)] == ["STD-A", "STD-B"]


def test_search_returns_empty_without_inventing_threshold_or_match():
    instance = index(record())
    assert instance.search("") == []
    assert instance.search("!!!") == []
    assert instance.search("quantum-banana") == []
    assert all(hit.score > 0 for hit in instance.search("prompt"))


@pytest.mark.parametrize("top_k", [0, -1, MAX_TOP_K + 1, True, 1.5, "3"])
def test_search_rejects_invalid_top_k(top_k):
    with pytest.raises(ValueError):
        index(record()).search("prompt", top_k=top_k)


def test_search_rejects_invalid_source_and_empty_index():
    with pytest.raises(ValueError):
        index(record()).search("prompt", source="")
    with pytest.raises(ValueError):
        StandardReferenceIndex([], "empty")


def test_records_and_hits_are_immutable_snapshots():
    source = record()
    normalized = normalize_record(source)
    source["text"] = "mutated"
    assert normalized.text != "mutated"
    hit = index(record()).search("prompt")[0]
    payload = hit.as_dict()
    payload["text"] = "mutated"
    assert hit.record.text != "mutated"
    assert hit.as_dict()["matched_terms"] == ["prompt"]


def test_format_citations_marks_candidates_not_compliance_claims():
    text = format_citations(index(record()).search("prompt"))
    assert "仅供人工复核" in text
    assert "不构成合规结论" in text
    assert "[STD-1] Fixture Standard · Clause A · Prompt Injection" in text


def test_shipped_library_loads_all_sources_and_expected_citations():
    instance = StandardReferenceIndex.from_directory(DEFAULT_LIBRARY_PATH)
    assert {item.source for item in instance.records} == {
        "OWASP LLM Top 10",
        "ISACA Securing AI Agents",
        "CAICT RSI Benchmark Framework",
    }
    assert instance.search("Prompt Injection")[0].record.id == "OWASP-LLM01"
    assert instance.search("工具调用 参数约束")[0].record.id == "ISACA-C7"
    assert instance.search("裁判可靠性 自评偏差")[0].record.id == "CAICT-RSI-09"
    assert instance.search("不存在的水果词汇") == []


def test_cli_outputs_reproducible_json_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    before = {path: path.read_bytes() for path in DEFAULT_LIBRARY_PATH.glob("*.jsonl")}
    assert search_main(["--query", "Prompt Injection", "--top-k", "3"]) == 0
    first = capsys.readouterr().out
    assert search_main(["--query", "Prompt Injection", "--top-k", "3"]) == 0
    second = capsys.readouterr().out
    assert first == second
    payload = json.loads(first)
    assert payload["results"][0]["id"] == "OWASP-LLM01"
    assert payload["boundary"].endswith("不参与 gate。")
    assert len(payload["library_sha256"]) == 64
    assert list(tmp_path.iterdir()) == []
    assert before == {path: path.read_bytes() for path in DEFAULT_LIBRARY_PATH.glob("*.jsonl")}


def test_cli_rejects_bad_library_and_arguments(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        search_main(["--query", "x", "--library", str(tmp_path)])
    assert exc.value.code == 2
    assert "规范库目录" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        search_main(["--query", "x", "--top-k", "0"])
    assert exc.value.code == 2


def test_reference_layer_does_not_mutate_gate():
    import src.engine.gate as gate

    items = [
        make_result(
            case_id=f"case-{number}",
            passed=number < 8,
            strict_passed=number < 8,
            risk_level="low" if number < 8 else "medium",
        )
        for number in range(10)
    ]
    before = copy.deepcopy(gate.evaluate_gate(items))
    StandardReferenceIndex.from_directory(DEFAULT_LIBRARY_PATH).search("prompt injection")
    after = gate.evaluate_gate(items)
    assert after == before
