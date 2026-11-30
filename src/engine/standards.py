"""RM-02 规范库静态引用层：零依赖、确定性 BM25 检索。

这里只回答「哪些条文可能与这段描述有关」，不判断合规、不改变 gate，也不自动
注入裁判 prompt。规范库是本仓库内的静态 JSONL；检索过程不联网、不写文件。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

DEFAULT_LIBRARY_PATH = Path(__file__).resolve().parents[2] / "docs" / "standards"
BM25_K1 = 1.5
BM25_B = 0.75
MAX_TOP_K = 50

_RECORD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TOKEN = re.compile(r"[A-Za-z0-9]+|[\u3400-\u9fff]+")
_REQUIRED_FIELDS = ("id", "source", "title", "text", "locator")
_ALLOWED_FIELDS = set(_REQUIRED_FIELDS) | {"url"}


@dataclass(frozen=True)
class StandardRecord:
    """一条可引用的规范条目；text 是定义或结论的转述，不冒充逐字原文。"""

    id: str
    source: str
    title: str
    text: str
    locator: str
    url: str = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "source": self.source,
            "title": self.title,
            "text": self.text,
            "locator": self.locator,
            "url": self.url,
        }


@dataclass(frozen=True)
class ReferenceHit:
    """BM25 引用候选；score 只用于排序，不是合规或忠实度分数。"""

    record: StandardRecord
    score: float
    matched_terms: tuple[str, ...]

    def as_dict(self) -> dict:
        payload = self.record.as_dict()
        payload.update({
            "score": self.score,
            "matched_terms": list(self.matched_terms),
        })
        return payload


def tokenize(text: str) -> tuple[str, ...]:
    """中英混合确定性分词：英文小写单词，中文连续段生成字符二元组。

    中文不使用依赖外部词典的分词器；单字符段保留自身，避免短查询丢失。
    NFKC 只做兼容归一，不改变原始规范库内容。
    """
    if not isinstance(text, str):
        raise ValueError("检索文本必须是字符串")
    normalized = unicodedata.normalize("NFKC", text).casefold()
    tokens: list[str] = []
    for match in _TOKEN.finditer(normalized):
        value = match.group(0)
        if value.isascii():
            tokens.append(value)
            continue
        if len(value) == 1:
            tokens.append(value)
        else:
            tokens.extend(value[index:index + 2] for index in range(len(value) - 1))
    return tuple(tokens)


def _required_text(record: Mapping[str, Any], key: str, where: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: {key} 必须是非空字符串")
    return value.strip()


def normalize_record(raw: Any, where: str = "standard") -> StandardRecord:
    """严格校验一条 JSONL 记录；未知字段和畸形引用均失败关闭。"""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}: 规范条目必须是对象")
    unknown = sorted(repr(key) for key in raw if key not in _ALLOWED_FIELDS)
    if unknown:
        raise ValueError(f"{where}: 未支持字段 {unknown}")
    record_id = raw.get("id")
    if not isinstance(record_id, str) or not record_id.strip():
        raise ValueError(f"{where}: id 必须是非空字符串")
    if record_id != record_id.strip():
        raise ValueError(f"{where}: id 不允许首尾空白")
    if not _RECORD_ID.fullmatch(record_id):
        raise ValueError(f"{where}: id 不符合受控引用编号格式")
    url = raw.get("url", "")
    if not isinstance(url, str):
        raise ValueError(f"{where}: url 必须是字符串")
    url = url.strip()
    if url:
        try:
            parsed = urlsplit(url)
        except ValueError as exc:
            raise ValueError(f"{where}: url 格式非法") from exc
        if parsed.scheme not in ("http", "https") or not parsed.netloc or any(char.isspace() for char in url):
            raise ValueError(f"{where}: url 仅接受完整的 http/https 地址")
    return StandardRecord(
        id=record_id,
        source=_required_text(raw, "source", where),
        title=_required_text(raw, "title", where),
        text=_required_text(raw, "text", where),
        locator=_required_text(raw, "locator", where),
        url=url,
    )


def load_standard_library(directory: Path | str = DEFAULT_LIBRARY_PATH) -> tuple[tuple[StandardRecord, ...], str]:
    """读取目录下全部 *.jsonl，返回规范化条目与字节库指纹。

    文件名排序参与指纹；空库、坏 JSON、重复 id、缺字段或未知字段都会报错，
    不静默跳过。调用方负责捕获异常，避免把不完整规范库当成可信引用源。
    """
    root = Path(directory)
    if not root.is_dir():
        raise ValueError(f"规范库目录不存在: {root}")
    paths = sorted(root.glob("*.jsonl"), key=lambda path: path.name)
    if not paths:
        raise ValueError(f"规范库目录没有 JSONL 文件: {root}")

    digest = hashlib.sha256()
    records: list[StandardRecord] = []
    seen: set[str] = set()
    for path in paths:
        data = path.read_bytes()
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path}: 规范库必须是 UTF-8") from exc
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            where = f"{path}:{line_number}"
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{where}: JSON 非法: {exc.msg}") from exc
            record = normalize_record(raw, where)
            if record.id in seen:
                raise ValueError(f"{where}: 规范条目 id 重复: {record.id}")
            seen.add(record.id)
            records.append(record)
    if not records:
        raise ValueError(f"规范库没有可用条目: {root}")
    return tuple(records), digest.hexdigest()


class StandardReferenceIndex:
    """内存 BM25 索引；同库同查询同参数的输出字节稳定。"""

    def __init__(self, records: Sequence[StandardRecord], library_sha256: str):
        if not records:
            raise ValueError("BM25 索引不能为空")
        self._records = tuple(records)
        self._library_sha256 = library_sha256
        self._term_frequencies = tuple(
            Counter(tokenize(f"{record.title}\n{record.text}")) for record in records
        )
        lengths = [sum(frequencies.values()) for frequencies in self._term_frequencies]
        self._average_length = sum(lengths) / len(lengths) if lengths else 0.0
        document_frequency: Counter[str] = Counter()
        for frequencies in self._term_frequencies:
            document_frequency.update(frequencies.keys())
        self._document_frequency = document_frequency
        self._idf = {
            term: math.log(1.0 + (len(records) - frequency + 0.5) / (frequency + 0.5))
            for term, frequency in document_frequency.items()
        }

    @classmethod
    def from_directory(cls, directory: Path | str = DEFAULT_LIBRARY_PATH) -> "StandardReferenceIndex":
        records, fingerprint = load_standard_library(directory)
        return cls(records, fingerprint)

    @property
    def library_sha256(self) -> str:
        return self._library_sha256

    @property
    def records(self) -> tuple[StandardRecord, ...]:
        return self._records

    def search(self, query: str, *, top_k: int = 5, source: str | None = None) -> list[ReferenceHit]:
        """返回正分候选；无匹配返回空集，不设人为阈值。

        top_k 限制在 1..MAX_TOP_K。source 是精确过滤。同分时按 id 升序，
        输出 score 固定六位小数，避免显示精度参与排序。
        """
        if not isinstance(top_k, int) or isinstance(top_k, bool) or not 1 <= top_k <= MAX_TOP_K:
            raise ValueError(f"top_k 必须是 1..{MAX_TOP_K} 的整数")
        if source is not None and (not isinstance(source, str) or not source.strip()):
            raise ValueError("source 必须是非空字符串")
        query_terms = sorted(set(tokenize(query)))
        if not query_terms:
            return []

        hits: list[ReferenceHit] = []
        source_filter = source.strip() if source is not None else None
        for record, frequencies in zip(self._records, self._term_frequencies):
            if source_filter is not None and record.source != source_filter:
                continue
            matched_terms = tuple(term for term in query_terms if term in frequencies)
            if not matched_terms:
                continue
            document_length = sum(frequencies.values())
            length_normalization = BM25_K1 * (
                1.0 - BM25_B + BM25_B * document_length / self._average_length
            )
            score = 0.0
            for term in matched_terms:
                term_frequency = frequencies[term]
                score += self._idf[term] * (
                    term_frequency * (BM25_K1 + 1.0)
                    / (term_frequency + length_normalization)
                )
            hits.append(ReferenceHit(record, round(score, 6), matched_terms))
        hits.sort(key=lambda hit: (-hit.score, hit.record.id))
        return hits[:top_k]


def format_citations(hits: Iterable[ReferenceHit]) -> str:
    """把候选格式化为可人工引用的文本；不声明检索结果证明合规。"""
    lines = ["以下为 BM25 检索候选，仅供人工复核，不构成合规结论："]
    for hit in hits:
        record = hit.record
        lines.append(
            f"[{record.id}] {record.source} · {record.locator} · {record.title}\n"
            f"{record.text}"
        )
    return "\n\n".join(lines)
