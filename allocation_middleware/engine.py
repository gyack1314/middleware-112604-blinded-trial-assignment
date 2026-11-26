"""Package compatibility alias for engine-style imports."""

from .service import AllocationService

Engine = AllocationService
AllocationEngine = AllocationService
__all__ = ["Engine", "AllocationEngine", "AllocationService"]
