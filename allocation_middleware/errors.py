"""Typed errors used by the allocation middleware.

The scenario/HTTP layers convert these into stable JSON error objects.  They
also inherit from :class:`ValueError` so callers that use broad
``assertRaises(ValueError)`` checks continue to work.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class MiddlewareError(ValueError):
    """Base class for all expected middleware failures."""

    code = "middleware_error"
    http_status = 400
    default_message = "分配中间件无法处理该请求"

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        details: Optional[Dict[str, Any]] = None,
        **extra: Any,
    ) -> None:
        payload: Dict[str, Any] = dict(details or {})
        payload.update(extra)
        self.details = payload
        super().__init__(message or self.default_message)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "error": self.code,
            "message": str(self),
            "details": self.details,
        }


class MissingInformationError(MiddlewareError):
    code = "missing_information"
    http_status = 400
    default_message = "资料不完整，无法处理请求"


class InvalidPlanError(MiddlewareError):
    code = "invalid_plan"
    http_status = 422
    default_message = "实验计划无效"


class PlanConflictError(MiddlewareError):
    code = "plan_conflict"
    http_status = 409
    default_message = "实验计划已经以不同内容发布"


class UnknownTrialError(MiddlewareError):
    code = "unknown_trial"
    http_status = 404
    default_message = "找不到对应试验计划"


class UnknownStratumError(MiddlewareError):
    code = "unknown_stratum"
    http_status = 404
    default_message = "找不到对应组别"


class UnknownSequenceError(MiddlewareError):
    code = "unknown_sequence"
    http_status = 404
    default_message = "找不到对应序列/素材池"


class UnknownAssignmentError(MiddlewareError):
    code = "unknown_assignment"
    http_status = 404
    default_message = "找不到对应分配或呈现引用"


class SiteUnavailableError(MiddlewareError):
    code = "site_unavailable"
    http_status = 403
    default_message = "站点当前不可办理该试验"


class SiteMismatchError(MiddlewareError):
    code = "site_mismatch"
    http_status = 403
    default_message = "终态报告站点与引用所属站点不一致"


class StratumEndedError(MiddlewareError):
    code = "stratum_ended"
    http_status = 409
    default_message = "该组已经结束接待，不再接受新签到"


class QuotaExhaustedError(MiddlewareError):
    code = "stratum_quota_exhausted"
    http_status = 409
    default_message = "该组所有可安排序列名额均已耗尽"


class NoAllocatableSequenceError(MiddlewareError):
    code = "no_allocatable_sequence"
    http_status = 409
    default_message = "当前没有可安排的序列（可能已全部暂停）"


class ParticipantAlreadyRegisteredError(MiddlewareError):
    code = "participant_already_registered"
    http_status = 409
    default_message = "该参与者在本试验已有有效分配"


class IdempotencyConflictError(MiddlewareError):
    code = "idempotency_conflict"
    http_status = 409
    default_message = "同一请求编号携带了不同内容"


class InvalidTerminalStateError(MiddlewareError):
    code = "invalid_terminal_state"
    http_status = 422
    default_message = "终态名称不合法"


class UnauthorizedAnalystError(MiddlewareError):
    code = "unauthorized_analyst"
    http_status = 403
    default_message = "分析方未获授权揭盲"


class RevealNotDueError(MiddlewareError):
    code = "reveal_not_due"
    http_status = 403
    default_message = "尚未到达计划约定的揭盲时间"


class StratumNotEndedError(MiddlewareError):
    code = "stratum_not_ended"
    http_status = 409
    default_message = "组别尚未结束接待，不能作最终揭盲"


class StatePersistenceError(MiddlewareError):
    code = "state_persistence_error"
    http_status = 500
    default_message = "状态持久化失败"


ERROR_CLASSES = {
    cls.code: cls
    for cls in (
        MiddlewareError,
        MissingInformationError,
        InvalidPlanError,
        PlanConflictError,
        UnknownTrialError,
        UnknownStratumError,
        UnknownSequenceError,
        UnknownAssignmentError,
        SiteUnavailableError,
        SiteMismatchError,
        StratumEndedError,
        QuotaExhaustedError,
        NoAllocatableSequenceError,
        ParticipantAlreadyRegisteredError,
        IdempotencyConflictError,
        InvalidTerminalStateError,
        UnauthorizedAnalystError,
        RevealNotDueError,
        StratumNotEndedError,
        StatePersistenceError,
    )
}


def error_from_dict(payload: Dict[str, Any]) -> MiddlewareError:
    """Reconstruct a typed error from its serialized form."""

    code = payload.get("code", MiddlewareError.code)
    cls = ERROR_CLASSES.get(code, MiddlewareError)
    return cls(payload.get("message"), details=payload.get("details") or {})
