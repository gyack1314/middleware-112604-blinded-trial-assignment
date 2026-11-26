"""Package compatibility alias for ``allocation_middleware.allocation``."""

from .service import AllocationService

Allocation = AllocationService
AllocationMiddleware = AllocationService
__all__ = ["Allocation", "AllocationService", "AllocationMiddleware"]
