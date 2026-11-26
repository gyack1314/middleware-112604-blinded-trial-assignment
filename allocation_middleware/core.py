"""Compatibility re-export; the implementation lives in :mod:`service`."""

from .errors import *  # noqa: F401,F403
from .service import *  # noqa: F401,F403
from .service import AllocationService

AllocationMiddleware = AllocationService
Engine = AllocationService
