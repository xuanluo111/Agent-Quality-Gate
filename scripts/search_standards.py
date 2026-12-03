#!/usr/bin/env python3
"""RM-02 规范库只读检索：输出可引用的条文候选，不参与评测判定。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.engine.standards import DEFAULT_LIBRARY_PATH, StandardReferenceIndex


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="离线 BM25 规范库引用检索（只读，不进 gate）")
    parser.add_argument("--query", required=True, help="待检索的自然语言描述")
    parser.add_argument("--top-k", type=int, default=5, help="候选条数，1..50")
    parser.add_argument("--source", help="按来源精确过滤")
    parser.add_argument("--library", type=Path, default=DEFAULT_LIBRARY_PATH, help="规范 JSONL 目录")
    args = parser.parse_args(argv)

    try:
        index = StandardReferenceIndex.from_directory(args.library)
        hits = index.search(args.query, top_k=args.top_k, source=args.source)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    payload = {
        "query": args.query,
        "source": args.source,
        "top_k": args.top_k,
        "library_sha256": index.library_sha256,
        "results": [hit.as_dict() for hit in hits],
        "boundary": "引用候选仅供人工复核；不是合规结论，不自动注入裁判，不参与 gate。",
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
