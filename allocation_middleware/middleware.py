"""Package compatibility alias for ``allocation_middleware.middleware``."""

from .service import AllocationService

AllocationMiddleware = AllocationService
Middleware = AllocationService
__all__ = ["AllocationMiddleware", "Middleware", "AllocationService"]
