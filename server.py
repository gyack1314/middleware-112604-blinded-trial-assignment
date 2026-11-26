"""Compatibility entry point: ``python server.py``."""

import argparse
import os

from allocation_middleware.http_server import run_server


def main() -> None:
    parser = argparse.ArgumentParser(description="启动分配中间件 HTTP 服务")
    parser.add_argument("--host", default=os.environ.get("ALLOCATION_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", os.environ.get("ALLOCATION_PORT", "8000"))),
    )
    parser.add_argument("--state", default=os.environ.get("ALLOCATION_STATE_PATH"))
    args = parser.parse_args()
    run_server(args.host, args.port, args.state)


if __name__ == "__main__":
    main()
