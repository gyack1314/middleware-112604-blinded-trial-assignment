"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from .http_server import run_server
from .scenario import outputs_to_jsonl, run_file


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="跨站盲实验分配中间件")
    parser.add_argument("--state", help="JSON 状态文件路径；缺省仅用内存快照")
    sub = parser.add_subparsers(dest="command")

    scenario = sub.add_parser("scenario", help="按顺序执行一个或多个 JSONL 演练文件")
    scenario.add_argument("paths", nargs="+", type=Path)
    scenario.add_argument("--state", default=argparse.SUPPRESS, help="JSON 状态文件路径（子命令形式）")
    scenario.add_argument("--out", type=Path, help="把每条响应写成 JSONL")
    scenario.add_argument("--strict", action="store_true", help="遇到业务错误时以非零状态退出")

    serve = sub.add_parser("serve", help="启动标准库 HTTP 服务")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    if argv is None:
        argv = sys.argv[1:]
    argv = list(argv)
    # Friendly form: ``python middleware.py [--state S] path/to/scenario.jsonl``.
    known_commands = {"scenario", "serve"}
    if argv and argv[0] not in known_commands and argv[0] not in {"-h", "--help"}:
        if argv[0] == "--state" and len(argv) >= 2:
            argv = [*argv[:2], "scenario", *argv[2:]]
        else:
            argv = ["scenario", *argv]
    args = parser.parse_args(argv)

    if args.command == "serve":
        run_server(args.host, args.port, args.state)
        return 0

    if args.command == "scenario":
        state_path = args.state
        all_outputs = []
        for path in args.paths:
            _service, outputs = run_file(path, state_path=state_path)
            all_outputs.extend(outputs)
        text = outputs_to_jsonl(all_outputs)
        if args.out:
            args.out.write_text(text, encoding="utf-8")
        else:
            sys.stdout.write(text)
        if args.strict and any(not row.get("ok") for row in all_outputs):
            return 1
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
