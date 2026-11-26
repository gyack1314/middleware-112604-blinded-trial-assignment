"""Compatibility import path: ``import allocation``."""

from allocation_middleware import *  # noqa: F401,F403
from allocation_middleware.service import AllocationService

Allocator = AllocationService

if __name__ == "__main__":
    from allocation_middleware.cli import main

    raise SystemExit(main())
