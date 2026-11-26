"""Top-level engine compatibility module."""

from allocation_middleware import *  # noqa: F401,F403
from allocation_middleware.service import AllocationService

Engine = AllocationService
AllocationEngine = AllocationService

if __name__ == "__main__":
    from allocation_middleware.cli import main

    raise SystemExit(main())
