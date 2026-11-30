#!/usr/bin/env python3
"""RM-10 AgentTrace → OTLP/JSON 只读导出；不联网、不参与判定。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.engine.otlp import DEFAULT_SERVICE_NAME, load_traces, parse_start_time, traces_to_otlp


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="离线导出 OTLP/JSON（stdout，不连接 collector，不进 gate）")
    parser.add_argument("input", type=Path, help="AgentTrace JSON/JSONL 或 results.jsonl")
    parser.add_argument("--start-time", required=True, help="批次起始时间：Unix 纳秒整数或带时区 RFC3339")
    parser.add_argument("--format", choices=("auto", "trace", "results"), default="auto")
    parser.add_argument("--service-name", default=DEFAULT_SERVICE_NAME)
    parser.add_argument("--include-payloads", action="store_true", help="显式导出回复、错误与工具载荷（默认关闭）")
    parser.add_argument("--compact", action="store_true", help="输出紧凑 JSON")
    args = parser.parse_args(argv)

    try:
        traces = load_traces(args.input, format=args.format)
        payload = traces_to_otlp(
            traces,
            start_time_unix_nano=parse_start_time(args.start_time),
            service_name=args.service_name,
            include_payloads=args.include_payloads,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print(json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        indent=None if args.compact else 2,
        separators=None if args.compact else (",", ": "),
        allow_nan=False,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
