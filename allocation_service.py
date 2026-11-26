"""Compatibility import path: ``import allocation_service``."""

from allocation_middleware import *  # noqa: F401,F403
from allocation_middleware.service import AllocationService

AllocationService = AllocationService

if __name__ == "__main__":
    from allocation_middleware.cli import main

    raise SystemExit(main())
