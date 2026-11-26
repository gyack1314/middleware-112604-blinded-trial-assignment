"""Package compatibility alias for allocator-style imports."""

from .service import AllocationService

Allocator = AllocationService
__all__ = ["Allocator", "AllocationService"]
