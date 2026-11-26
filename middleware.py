"""Compatibility import path: ``import middleware``."""

from allocation_middleware import *  # noqa: F401,F403
from allocation_middleware.http_server import create_server, run_server
from allocation_middleware.service import AllocationService

AllocationMiddleware = AllocationService
create_app = create_server
app = create_server

__all__ = [name for name in globals() if not name.startswith("_")]


if __name__ == "__main__":
    from allocation_middleware.cli import main

    raise SystemExit(main())
