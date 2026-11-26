"""Application factory compatibility module.

``app`` is the standard-library server factory.  It is intentionally not a
third-party WSGI/ASGI object because the drill environment only guarantees the
Python standard library.
"""

import os

from allocation_middleware.http_server import create_server, run_server

app = create_server
application = create_server
create_app = create_server


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="启动分配中间件 HTTP 服务")
    parser.add_argument("--host", default=os.environ.get("ALLOCATION_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", os.environ.get("ALLOCATION_PORT", "8000"))),
    )
    parser.add_argument("--state", default=os.environ.get("ALLOCATION_STATE_PATH"))
    args = parser.parse_args()
    run_server(args.host, args.port, args.state)
