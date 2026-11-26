"""Python allocation middleware for multi-site blinded presentation drills."""

from .errors import (
    ERROR_CLASSES,
    IdempotencyConflictError,
    InvalidPlanError,
    InvalidTerminalStateError,
    MiddlewareError,
    MissingInformationError,
    NoAllocatableSequenceError,
    ParticipantAlreadyRegisteredError,
    PlanConflictError,
    QuotaExhaustedError,
    RevealNotDueError,
    SiteMismatchError,
    SiteUnavailableError,
    StatePersistenceError,
    StratumEndedError,
    StratumNotEndedError,
    UnauthorizedAnalystError,
    UnknownAssignmentError,
    UnknownSequenceError,
    UnknownStratumError,
    UnknownTrialError,
)
from .scenario import run_file, run_records, run_scenario, simulate
from .service import AllocationService

# Descriptive aliases for host applications and tests.
AllocationMiddleware = AllocationService
AllocationManager = AllocationService
AllocationCoordinator = AllocationService
AssignmentCoordinator = AllocationService
AllocationSystem = AllocationService
AssignmentService = AllocationService
TrialAllocator = AllocationService
BlindAllocationService = AllocationService
Allocation = AllocationService
Allocator = AllocationService
Coordinator = AllocationService
Manager = AllocationService
Middleware = AllocationService
Service = AllocationService
AllocationError = MiddlewareError

__all__ = [
    "AllocationService",
    "AllocationMiddleware",
    "AllocationManager",
    "AllocationCoordinator",
    "AssignmentCoordinator",
    "AllocationSystem",
    "AssignmentService",
    "TrialAllocator",
    "BlindAllocationService",
    "Allocation",
    "Allocator",
    "Coordinator",
    "Manager",
    "Middleware",
    "Service",
    "run_file",
    "run_records",
    "run_scenario",
    "simulate",
    "create_service",
    "MiddlewareError",
    "AllocationError",
    "ERROR_CLASSES",
    "IdempotencyConflictError",
    "InvalidPlanError",
    "InvalidTerminalStateError",
    "MissingInformationError",
    "NoAllocatableSequenceError",
    "ParticipantAlreadyRegisteredError",
    "PlanConflictError",
    "QuotaExhaustedError",
    "RevealNotDueError",
    "SiteMismatchError",
    "SiteUnavailableError",
    "StatePersistenceError",
    "StratumEndedError",
    "StratumNotEndedError",
    "UnauthorizedAnalystError",
    "UnknownAssignmentError",
    "UnknownSequenceError",
    "UnknownStratumError",
    "UnknownTrialError",
]

__version__ = "1.0.0"


def create_service(state_path=None, **kwargs):
    """Construct an :class:`AllocationService` (factory alias)."""

    return AllocationService(state_path, **kwargs)
