"""Core allocation, confirmation, persistence and controlled reveal logic.

The service is intentionally framework-free.  Both the JSONL scenario runner
and the standard-library HTTP adapter call the same methods here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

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
    error_from_dict,
)

# Assignment statuses
ALLOCATED = "allocated"
NOT_STARTED = "not_started"
PAUSED = "paused"  # retained as a value for externally supplied/effective state
SHOWN = "shown"
NEVER = "never_presented"
UNKNOWN = "unknown"
FROZEN = "conflict_frozen"

# Occupying statuses are everything except a proven never-presentation.  A
# frozen conflict is deliberately included so it can never look like fresh,
# reusable quota.
OCCUPYING_STATUSES = {ALLOCATED, NOT_STARTED, PAUSED, SHOWN, UNKNOWN, FROZEN}
TERMINAL_OK_STATUSES = {SHOWN, NEVER}

NEVER_ALIASES = {"never", "never_presented", "not_presented", "never-shown"}
NOT_STARTED_ALIASES = {"not_started", "not-begun", "not_begun", "site_not_open", "before_open"}
UNKNOWN_ALIASES = {"unknown", "unprovable", "indeterminate", "cannot_prove"}
SHOWN_ALIASES = {"shown", "presented", "presentation_confirmed", "did_show"}
EXITED_ALIASES = {"exited", "completed", "finished", "participant_exited"}

ENTRY_POINTS = {
    "service": "/v1",
    "health": "/healthz",
    "plans": "/v1/plans",
    "arrivals": "/v1/arrivals",
    "presentations": "/v1/presentations",
    "returns": "/v1/returns",
    "pauses": "/v1/pauses",
    "endings": "/v1/endings",
    "reveals": "/v1/reveals",
    "messages": "/v1/messages",
    "reference": "/v1/references/{reference}",
    "site_references": "/v1/sites/{site}/references",
    "stratum_inspection": "/v1/trials/{trial}/strata/{stratum}",
}


def _new_state() -> Dict[str, Any]:
    return {"version": 1, "idempotency": {}, "refs": {}, "trials": {}}


def _deep(value: Any) -> Any:
    return copy.deepcopy(value)


def _canonical_fingerprint(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _nonempty_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _first(data: Mapping[str, Any], names: Iterable[str]) -> Any:
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return None


def _call_data(
    args: Tuple[Any, ...],
    kwargs: Dict[str, Any],
    positional_names: Sequence[str],
) -> Dict[str, Any]:
    if args and isinstance(args[0], Mapping):
        data = dict(args[0])
        if len(args) > 1:
            raise TypeError("如果第一个参数是对象，则不应再提供位置参数")
        data.update(kwargs)
        return data
    data: Dict[str, Any] = {}
    for index, name in enumerate(positional_names):
        if index < len(args):
            data[name] = args[index]
    if len(args) > len(positional_names):
        raise TypeError(f"最多接受 {len(positional_names)} 个位置参数")
    data.update(kwargs)
    return data


def _pairs_from_window(value: Any) -> Optional[List[Tuple[Any, Any]]]:
    """Normalize one site's availability configuration into window pairs."""

    if value is None:
        return None
    if isinstance(value, Mapping):
        start = _first(value, ("start", "from", "open", "opens", "opens_at", "available_from", "begin"))
        end = _first(value, ("end", "to", "until", "closes_at", "available_to", "close"))
        if start is None or end is None:
            raise InvalidPlanError("时段对象需要开始和结束字段", details={"window": value})
        return [(start, end)]
    if isinstance(value, (list, tuple)):
        if len(value) == 2 and not isinstance(value[0], (list, tuple, Mapping)):
            return [(value[0], value[1])]
        windows: List[Tuple[Any, Any]] = []
        for item in value:
            parsed = _pairs_from_window(item)
            if parsed is None:
                continue
            windows.extend(parsed)
        return windows
    raise InvalidPlanError("无法识别的站点时段格式", details={"window": value})


def normalize_sites(
    sites_value: Any,
    extra_windows: Any = None,
    schedule: Any = None,
    hours: Any = None,
) -> Tuple[List[str], Dict[str, Optional[List[Tuple[Any, Any]]]]]:
    """Return site IDs and normalized windows.

    A ``None`` window value means "no time restriction"; an empty list means
    explicitly no available window.
    """

    windows_source = extra_windows
    if windows_source is None:
        windows_source = schedule
    if windows_source is None:
        windows_source = hours

    site_ids: List[str] = []
    configured_windows: Dict[str, Any] = {}

    if isinstance(sites_value, str):
        site_ids = [sites_value]
        configured_windows[sites_value] = None
    elif isinstance(sites_value, Mapping):
        for site, config in sites_value.items():
            sid = _nonempty_id(site)
            if not sid:
                continue
            site_ids.append(sid)
            if isinstance(config, Mapping):
                configured_windows[sid] = _first(
                    config, ("windows", "window", "schedule", "hours", "availability")
                )
                if configured_windows[sid] is None:
                    start = _first(config, ("available_from", "opens_at", "open", "opens", "start", "from"))
                    end = _first(config, ("available_to", "closes_at", "close", "end", "until", "to"))
                    if start is not None and end is not None:
                        configured_windows[sid] = [(start, end)]
            elif isinstance(config, (list, tuple)):
                configured_windows[sid] = config
            else:
                configured_windows[sid] = None
    elif isinstance(sites_value, (list, tuple)):
        for item in sites_value:
            if isinstance(item, Mapping):
                sid = _nonempty_id(_first(item, ("id", "site", "site_id", "name")))
                if not sid:
                    raise InvalidPlanError("站点对象缺少 id/site", details={"site": item})
                site_ids.append(sid)
                configured_windows[sid] = _first(
                    item, ("windows", "window", "schedule", "hours", "availability")
                )
                if configured_windows[sid] is None:
                    start = _first(item, ("available_from", "opens_at", "open", "opens", "start", "from"))
                    end = _first(item, ("available_to", "closes_at", "close", "end", "until", "to"))
                    if start is not None and end is not None:
                        configured_windows[sid] = [(start, end)]
            else:
                sid = _nonempty_id(item)
                if sid:
                    site_ids.append(sid)
    elif sites_value is not None:
        raise InvalidPlanError("sites 应为数组或对象", details={"sites": sites_value})

    if isinstance(windows_source, Mapping):
        for site, window in windows_source.items():
            sid = _nonempty_id(site)
            if sid:
                configured_windows[sid] = window

    result: Dict[str, Optional[List[List[Any]]]] = {}
    for sid in site_ids:
        if sid not in configured_windows or configured_windows[sid] is None:
            # If an external windows map explicitly contains the site as an
            # empty list, preserve that; otherwise no restriction.
            if isinstance(windows_source, Mapping) and sid in windows_source:
                parsed = _pairs_from_window(windows_source[sid]) or []
                result[sid] = [[pair[0], pair[1]] for pair in parsed]
            else:
                result[sid] = None
        else:
            parsed = _pairs_from_window(configured_windows[sid]) or []
            result[sid] = [[pair[0], pair[1]] for pair in parsed]

    # De-duplicate while preserving plan order.
    deduped = list(dict.fromkeys(site_ids))
    return deduped, result


def _time_in_window(now: Any, start: Any, end: Any) -> bool:
    try:
        return start <= now <= end
    except TypeError:
        # Mixed string/number formats are a plan error rather than a site error.
        return False


def default_material(trial: str, stratum: str, sequence: str) -> Dict[str, Any]:
    """Generate a neutral local material description.

    The identifier is deterministic for a sequence but does not expose the
    plan's tie/order or assignment count.
    """

    digest = hashlib.sha256(f"{trial}\0{stratum}\0{sequence}".encode("utf-8")).hexdigest()[:18]
    return {
        "material_id": f"mat_{digest}",
        "kind": "local_synthetic_stimulus",
        "description": "本地生成的合成刺激素材包",
        "delivery": "one_time_reference",
    }


class AllocationService:
    """Thread-safe allocation middleware with JSON-file restart persistence."""

    def __init__(
        self,
        state_path: Optional[os.PathLike[str] | str] = None,
        state_file: Optional[os.PathLike[str] | str] = None,
        path: Optional[os.PathLike[str] | str] = None,
        storage_path: Optional[os.PathLike[str] | str] = None,
        *,
        clock: Any = time.time,
        entry_points: Optional[Mapping[str, str]] = None,
        **_ignored: Any,
    ) -> None:
        chosen_path = state_path if state_path is not None else (
            state_file if state_file is not None else (path if path is not None else storage_path)
        )
        if isinstance(chosen_path, Mapping):
            chosen_path = _first(chosen_path, ("state_path", "state_file", "path", "storage_path"))
        self.state_path = None if chosen_path in (None, "", ":memory:") else Path(chosen_path)
        self._clock = clock
        self._lock = threading.RLock()
        self.entry_points = dict(ENTRY_POINTS)
        if entry_points:
            self.entry_points.update(entry_points)
        self.state: Dict[str, Any] = _new_state()
        if self.state_path is not None:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            if self.state_path.exists():
                self._load_locked()
            else:
                self._save_locked()

    # ------------------------------------------------------------------
    # Persistence / lifecycle
    # ------------------------------------------------------------------
    def _load_locked(self) -> None:
        assert self.state_path is not None
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            loaded = json.loads(raw) if raw.strip() else _new_state()
            if not isinstance(loaded, dict) or "trials" not in loaded:
                raise ValueError("状态文件结构不正确")
            loaded.setdefault("version", 1)
            loaded.setdefault("idempotency", {})
            loaded.setdefault("refs", {})
            self.state = loaded
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise StatePersistenceError(
                f"无法恢复状态文件：{exc}", details={"path": str(self.state_path)}
            ) from exc

    def _save_locked(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.state_path.name}.", suffix=".tmp", dir=str(self.state_path.parent)
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(self.state, handle, ensure_ascii=False, indent=2, sort_keys=True)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, self.state_path)
                try:
                    self.state_path.chmod(0o600)
                except OSError:
                    pass
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError as exc:
            raise StatePersistenceError(
                f"无法写入状态文件：{exc}", details={"path": str(self.state_path)}
            ) from exc

    def restart(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Reload persisted state, or JSON-roundtrip in-memory state."""

        with self._lock:
            if self.state_path is not None and self.state_path.exists():
                self._load_locked()
                persistence = "file_reloaded"
            else:
                self.state = json.loads(json.dumps(self.state, ensure_ascii=False, default=str))
                persistence = "memory_snapshot_reloaded"
            return {
                "ok": True,
                "decision": "restarted",
                "persistence": persistence,
                "entry": self.discovery(public=False),
            }

    def save(self) -> None:
        """Flush the current state to the configured JSON file."""

        with self._lock:
            self._save_locked()

    def reload(self) -> Dict[str, Any]:
        """Reload from disk without changing the public restart result."""

        return self.restart()

    def load(self) -> None:
        with self._lock:
            if self.state_path is not None:
                self._load_locked()

    def reset(self) -> None:
        """Clear all in-memory state (mainly useful in tests)."""

        with self._lock:
            self.state = _new_state()
            self._save_locked()

    def discovery(self, *, public: bool = True) -> Dict[str, Any]:
        return {
            "service": "synthetic-presentation-allocation-middleware",
            "status": "available",
            "entry": self.entry_points["service"],
            "current_entry": self.entry_points["service"],
            "endpoints": _deep(self.entry_points),
            "persistent": self.state_path is not None,
            "state_path": str(self.state_path) if self.state_path and not public else None,
        }

    # ------------------------------------------------------------------
    # Generic dispatch used by JSONL and HTTP
    # ------------------------------------------------------------------
    def dispatch(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Process one message and always return a JSON-safe envelope.

        Supported call shapes::

            dispatch({"at": 1, "kind": "arrive", "record": {...}})
            dispatch("arrive", {...}, at=1)
            dispatch(1, "arrive", {...})
            dispatch(at=1, kind="arrive", record={...})
        """

        message_at = kwargs.pop("at", None)
        kind: Any = kwargs.pop("kind", None)
        record: Any = kwargs.pop("record", None)

        if args and isinstance(args[0], (str, bytes, bytearray)):
            raw = args[0]
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
            if text.lstrip().startswith("{"):
                try:
                    parsed_message = json.loads(text)
                except json.JSONDecodeError:
                    parsed_message = None
                if isinstance(parsed_message, Mapping):
                    args = (parsed_message, *args[1:])  # type: ignore[assignment]

        if args and isinstance(args[0], Mapping) and ("kind" in args[0] or "record" in args[0]):
            message = dict(args[0])
            kind = message.get("kind", kind)
            record = message.get("record", record) or {}
            message_at = message.get("at", message_at)
            if len(args) > 1 and message_at is None:
                message_at = args[1]
        elif len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], str):
            message_at, kind, record = args[0], args[1], args[2]
        elif len(args) == 2 and isinstance(args[0], str):
            kind, record = args
        elif len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], str):
            message_at = args[0]
            kind = args[1]
            record = args[2] if len(args) >= 3 else {}
        elif args and isinstance(args[0], str):
            kind = args[0]
            if len(args) >= 2:
                record = args[1]
        elif args and isinstance(args[0], Mapping):
            record = args[0]

        if record is None:
            record = {}
        if not isinstance(kind, str) or not kind:
            return {
                "ok": False,
                "error": MissingInformationError("缺少 kind").to_dict(),
            }
        if not isinstance(record, Mapping):
            return {
                "ok": False,
                "kind": kind,
                "at": message_at,
                "error": MissingInformationError("record 应为对象").to_dict(),
            }

        method = getattr(self, kind, None)
        if method is None and kind in {"check_in", "confirm_show"}:
            method = getattr(self, {"check_in": "arrive", "confirm_show": "show"}[kind])
        if method is None:
            return {
                "ok": False,
                "error": {
                    "code": "unknown_message_kind",
                    "error": "unknown_message_kind",
                    "message": f"不支持的消息类型：{kind}",
                    "details": {"kind": kind},
                },
            }
        try:
            result = method(dict(record), at=message_at, **kwargs)
            envelope: Dict[str, Any] = {"ok": True, "kind": kind, "at": message_at, "result": result}
            if isinstance(result, Mapping) and result.get("idempotent_replay"):
                envelope["replayed"] = True
            return envelope
        except Exception as exc:  # noqa: BLE001 - boundary converts all errors
            if isinstance(exc, MiddlewareError) or hasattr(exc, "to_dict"):
                error = exc.to_dict()  # type: ignore[attr-defined]
            else:
                error = {
                    "code": "internal_error",
                    "error": "internal_error",
                    "message": str(exc),
                    "details": {"type": type(exc).__name__},
                }
            return {"ok": False, "kind": kind, "at": message_at, "error": error}

    handle = dispatch
    handle_message = dispatch
    handle_event = dispatch
    process = dispatch
    process_message = dispatch
    process_event = dispatch

    # ------------------------------------------------------------------
    # Plan management
    # ------------------------------------------------------------------
    def publish_plan(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = _call_data(args, kwargs, ["plan"])
        plan = data.get("plan")
        if isinstance(plan, Mapping):
            merged = dict(plan)
            merged.update({k: v for k, v in data.items() if k != "plan" and v is not None})
            data = merged

        # Batch form: one trial with several strata/groups.
        strata_batch = _first(data, ("strata", "groups"))
        if isinstance(strata_batch, (list, tuple)):
            strata_batch = {stratum_id: {} for stratum_id in strata_batch}
        if isinstance(strata_batch, Mapping):
            outputs = []
            with self._lock:
                for stratum_id, stratum_plan in strata_batch.items():
                    if not isinstance(stratum_plan, Mapping):
                        raise InvalidPlanError("每个 stratum 计划应为对象")
                    one = dict(data)
                    one.pop("strata", None)
                    one.pop("groups", None)
                    one.update(stratum_plan)
                    one.setdefault("stratum", stratum_id)
                    outputs.append(self._publish_one_plan(one))
            return {"ok": True, "decision": "plans_published", "strata": outputs}

        with self._lock:
            result = self._publish_one_plan(data)
            self._save_locked()
            return result

    # Friendly aliases matching both operator wording and JSONL message kinds.
    plan = publish_plan
    open_plan = publish_plan
    start_plan = publish_plan
    declare_plan = publish_plan
    create_plan = publish_plan
    publish_experiment = publish_plan
    declare_experiment = publish_plan
    create_trial = publish_plan
    add_stratum = publish_plan
    create_stratum = publish_plan
    configure = publish_plan

    def _publish_one_plan(self, data: Mapping[str, Any]) -> Dict[str, Any]:
        at = _first(data, ("at", "now", "published_at"))
        trial = _nonempty_id(_first(data, ("trial", "trial_id", "experiment", "experiment_id")))
        stratum = _nonempty_id(_first(data, ("stratum", "stratum_id", "group", "group_id")))
        if not trial or not stratum:
            raise MissingInformationError(
                "plan 必须包含 trial 和 stratum/group",
                details={"missing": [n for n, v in (("trial", trial), ("stratum", stratum)) if not v]},
            )

        sequences_value = _first(data, ("sequences", "sequence_quotas", "quotas", "balance"))
        if isinstance(sequences_value, (list, tuple)):
            common_cap = _first(data, ("cap", "quota", "slots_per_sequence"))
            common_cap = 1 if common_cap is None else common_cap
            sequences_value = {str(seq): common_cap for seq in sequences_value}
        if not isinstance(sequences_value, Mapping) or not sequences_value:
            raise InvalidPlanError("sequences 应为非空对象：{序列: 名额}")
        sequences: Dict[str, Dict[str, Any]] = {}
        for raw_seq, raw_cap in sequences_value.items():
            seq = _nonempty_id(raw_seq)
            if not seq:
                raise InvalidPlanError("序列标识不能为空")
            if isinstance(raw_cap, bool) or not isinstance(raw_cap, int) or raw_cap < 0:
                raise InvalidPlanError(
                    "序列名额必须是非负整数", details={"sequence": seq, "cap": raw_cap}
                )
            sequences[seq] = {"cap": raw_cap, "paused": False}

        tie_value = _first(data, ("tie", "tie_order", "tie_break", "tiebreak"))
        if tie_value is None:
            tie = list(sequences)
        elif isinstance(tie_value, (list, tuple)):
            tie = [_nonempty_id(item) for item in tie_value]  # type: ignore[misc]
            tie = [item for item in tie if item]
            for seq in sequences:
                if seq not in tie:
                    tie.append(seq)
        else:
            raise InvalidPlanError("tie 应为序列数组")
        unknown_tie = [seq for seq in tie if seq not in sequences]
        if unknown_tie:
            raise InvalidPlanError("tie 包含未定义序列", details={"unknown": unknown_tie})

        sites_value = _first(data, ("sites", "site", "site_ids"))
        if sites_value is None:
            sites_value = _first(data, ("site_availability", "site_schedule", "schedule"))
        raw_windows = _first(
            data,
            (
                "site_windows",
                "site_availability",
                "windows",
                "time_windows",
                "availability_windows",
                "availability",
                "opening_hours",
            ),
        )
        slot_entries = _first(data, ("slots", "site_slots", "time_slots", "schedule"))
        if slot_entries is None and isinstance(raw_windows, (list, tuple)):
            slot_entries = raw_windows
        window_map: Dict[str, Any] = {}
        if isinstance(raw_windows, Mapping):
            window_map.update(raw_windows)
        if isinstance(slot_entries, Mapping):
            for site, windows in slot_entries.items():
                window_map.setdefault(site, windows)
        elif isinstance(slot_entries, (list, tuple)):
            for entry in slot_entries:
                if not isinstance(entry, Mapping):
                    continue
                site = _nonempty_id(_first(entry, ("site", "site_id", "id")))
                if not site:
                    continue
                if "at" in entry and "start" not in entry:
                    window = [[entry["at"], entry.get("end", entry["at"])]]
                else:
                    parsed = _pairs_from_window(entry)
                    window = [[pair[0], pair[1]] for pair in (parsed or [])]
                existing = window_map.get(site)
                if isinstance(existing, list):
                    existing.extend(window)
                else:
                    window_map[site] = window
        if not window_map:
            window_map = _first(data, ("site_schedule", "hours", "site_hours", "opening_hours"))
        site_ids, site_windows = normalize_sites(
            sites_value,
            extra_windows=window_map,
            schedule=None,
            hours=None,
        )
        if not site_ids:
            raise InvalidPlanError("计划必须至少定义一个可办站点")

        materials = _first(data, ("materials", "material_descriptions", "material_pool")) or {}
        if not isinstance(materials, Mapping):
            raise InvalidPlanError("materials 应为按序列索引的对象")

        analysts = _first(
            data,
            (
                "analysts",
                "authorized_analysts",
                "analysis_parties",
                "analysis",
                "reveal_allowed_for",
                "viewers",
            ),
        ) or []
        if isinstance(analysts, str):
            analysts = [analysts]
        if not isinstance(analysts, (list, tuple, set)):
            raise InvalidPlanError("analysts 应为标识数组")
        analysts = [_nonempty_id(item) for item in analysts if _nonempty_id(item)]

        reveal_at = _first(
            data,
            (
                "reveal_at",
                "unblind_at",
                "analysis_at",
                "disclose_at",
                "disclosure_at",
                "reveal_time",
            ),
        )
        if reveal_at is None:
            reveal_after = _first(data, ("reveal_after",))
            if not isinstance(reveal_after, bool):
                reveal_at = reveal_after
        reveal_rule = _first(data, ("reveal", "unblind", "disclosure"))
        if reveal_at is None and isinstance(reveal_rule, Mapping):
            reveal_at = _first(reveal_rule, ("at", "reveal_at", "after"))
            if isinstance(reveal_at, str) and reveal_at in {"end", "close", "closed", "after_end"}:
                reveal_at = None
        if isinstance(reveal_at, str) and reveal_at in {"end", "close", "closed", "after_end"}:
            reveal_at = None
        definition_fingerprint = _canonical_fingerprint(
            {
                "trial": trial,
                "stratum": stratum,
                "sequences": {seq: cfg["cap"] for seq, cfg in sequences.items()},
                "tie": tie,
                "sites": site_ids,
                "site_windows": site_windows,
                "materials": materials,
                "analysts": analysts,
                "reveal_at": reveal_at,
            }
        )

        trial_obj = self.state["trials"].setdefault(
            trial,
            {
                "id": trial,
                "created_at": at if at is not None else self._clock(),
                "next_assignment": 1,
                "strata": {},
                "assignments": [],
                "participants": {},
            },
        )
        existing = trial_obj["strata"].get(stratum)
        stratum_plan = {
            "id": stratum,
            "trial": trial,
            "sequences": sequences,
            "tie": tie,
            "sites": site_ids,
            "site_windows": site_windows,
            "materials": _deep(dict(materials)),
            "analysts": analysts,
            "reveal_at": reveal_at,
            "plan_fingerprint": definition_fingerprint,
            "reception_ended": False,
            "ended_at": None,
            "end_details": None,
            "assignment_ids": [],
            "published_at": at,
            "extra": {
                k: _deep(v)
                for k, v in data.items()
                if k
                not in {
                    "trial",
                    "trial_id",
                    "experiment",
                    "experiment_id",
                    "stratum",
                    "stratum_id",
                    "group",
                    "group_id",
                    "sequences",
                    "sequence_quotas",
                    "quotas",
                    "balance",
                    "tie",
                    "tie_order",
                    "tie_break",
                    "tiebreak",
                    "sites",
                    "site",
                    "site_ids",
                    "site_windows",
                    "windows",
                    "schedule",
                    "site_schedule",
                    "hours",
                    "site_hours",
                    "materials",
                    "material_descriptions",
                    "material_pool",
                    "analysts",
                    "authorized_analysts",
                    "analysis_parties",
                    "reveal_at",
                    "unblind_at",
                    "reveal_after",
                    "analysis_at",
                    "disclose_at",
                    "at",
                    "now",
                    "published_at",
                    "strata",
                    "groups",
                }
            },
        }
        if existing is not None:
            if existing.get("plan_fingerprint") != definition_fingerprint:
                raise PlanConflictError(
                    "该试验组已发布且计划内容不一致",
                    details={"trial": trial, "stratum": stratum},
                )
            return {
                "ok": True,
                "decision": "plan_unchanged",
                "trial": trial,
                "stratum": stratum,
                "sites": site_ids,
                "sequences": {k: v["cap"] for k, v in sequences.items()},
            }

        trial_obj["strata"][stratum] = stratum_plan
        return {
            "ok": True,
            "decision": "plan_published",
            "trial": trial,
            "stratum": stratum,
            "sites": site_ids,
            "tie": tie,
            "sequences": {seq: config["cap"] for seq, config in sequences.items()},
            "reveal_at": reveal_at,
        }

    # ------------------------------------------------------------------
    # Arrival / allocation
    # ------------------------------------------------------------------
    def arrive(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = _call_data(args, kwargs, ["trial", "stratum", "site", "participant", "request"])
        at = _first(data, ("at", "now", "timestamp", "received_at"))
        normalized = self._normalize_arrival(data, at)
        trial = normalized["trial"]
        request_id = normalized["request"]

        fingerprint_payload = {
            key: normalized[key]
            for key in ("trial", "stratum", "site", "participant", "request")
        }
        fingerprint = _canonical_fingerprint(fingerprint_payload)
        idem_key = f"arrive:{trial}:{normalized['stratum']}:{request_id}"

        with self._lock:
            prior = self.state["idempotency"].get(idem_key)
            if prior is not None:
                if prior.get("fingerprint") != fingerprint:
                    raise IdempotencyConflictError(
                        "request 编号已用于不同签到内容",
                        details={"request": request_id, "trial": trial},
                    )
                if not prior.get("ok"):
                    raise error_from_dict(prior["error"])
                result = _deep(prior["response"])
                result["idempotent_replay"] = True
                return result

            try:
                result = self._arrive_locked(normalized)
            except Exception as exc:
                if hasattr(exc, "to_dict"):
                    self.state["idempotency"][idem_key] = {
                        "fingerprint": fingerprint,
                        "ok": False,
                        "error": exc.to_dict(),  # type: ignore[attr-defined]
                    }
                    self._save_locked()
                raise

            self.state["idempotency"][idem_key] = {
                "fingerprint": fingerprint,
                "ok": True,
                "response": _deep(result),
            }
            self._save_locked()
            return _deep(result)

    check_in = arrive
    checkin = arrive
    sign_in = arrive
    register = arrive
    register_participant = arrive
    check_in_participant = arrive
    register_arrival = arrive
    allocate = arrive
    allocate_slot = arrive
    assign = arrive
    take_number = arrive
    take_slot = arrive
    take_assignment = arrive
    acquire = arrive
    fetch_assignment = arrive
    fetch_reference = arrive

    def _normalize_arrival(self, data: Mapping[str, Any], at: Any) -> Dict[str, Any]:
        trial = _nonempty_id(_first(data, ("trial", "trial_id", "experiment")))
        stratum = _nonempty_id(_first(data, ("stratum", "stratum_id", "group", "group_id")))
        site = _nonempty_id(_first(data, ("site", "site_id", "station")))
        participant = _nonempty_id(_first(data, ("participant", "participant_id", "subject", "subject_id")))
        request_id = _nonempty_id(_first(data, ("request", "request_id", "idempotency_key", "client_request_id")))
        missing = [
            name
            for name, value in (
                ("trial", trial),
                ("stratum", stratum),
                ("site", site),
                ("participant", participant),
            )
            if value is None
        ]
        if missing:
            raise MissingInformationError(
                "签到资料缺少必要字段", details={"missing": missing}
            )
        if request_id is None:
            # Allow callers that do not supply an explicit idempotency key:
            # identical arrivals still replay, while different participants do
            # not collide.
            request_id = "auto-" + _canonical_fingerprint(
                {"trial": trial, "stratum": stratum, "site": site, "participant": participant}
            )[:24]
        return {
            "trial": trial,
            "stratum": stratum,
            "site": site,
            "participant": participant,
            "request": request_id,
            "at": at if at is not None else self._clock(),
        }

    def _arrive_locked(self, data: Mapping[str, Any]) -> Dict[str, Any]:
        trial = data["trial"]
        stratum_id = data["stratum"]
        site = data["site"]
        participant = data["participant"]
        at = data["at"]

        trial_obj = self.state["trials"].get(trial)
        if trial_obj is None:
            raise UnknownTrialError(details={"trial": trial})
        stratum = trial_obj["strata"].get(stratum_id)
        if stratum is None:
            raise UnknownStratumError(details={"trial": trial, "stratum": stratum_id})

        # Replays are handled before this point and therefore keep their old
        # decision.  An explicitly ended stratum is closed even if a site
        # window would otherwise still be open.
        if stratum.get("reception_ended"):
            raise StratumEndedError(details={"trial": trial, "stratum": stratum_id})
        self._assert_site_open_locked(stratum, site, at)

        existing = self._active_participant_assignment_locked(trial_obj, participant)
        if existing is not None:
            result = self._assignment_decision_locked(
                trial_obj,
                existing,
                decision="existing_participant_assignment",
                duplicate=True,
            )
            result["message"] = "该参与者在本试验已有有效分配，未创建新名额"
            return result

        sequence, loads = self._choose_sequence_locked(stratum)
        if sequence is None:
            details = {
                "trial": trial,
                "stratum": stratum_id,
                "loads": loads,
                "caps": {seq: cfg["cap"] for seq, cfg in stratum["sequences"].items()},
                "paused": [seq for seq, cfg in stratum["sequences"].items() if cfg.get("paused")],
            }
            available = [
                seq
                for seq, cfg in stratum["sequences"].items()
                if not cfg.get("paused") and loads.get(seq, 0) < cfg["cap"]
            ]
            if not available and all(cfg.get("paused") for cfg in stratum["sequences"].values()):
                raise NoAllocatableSequenceError(details=details)
            raise QuotaExhaustedError(details=details)

        assignment_id = int(trial_obj["next_assignment"])
        trial_obj["next_assignment"] = assignment_id + 1
        reference = f"pres_{uuid.uuid4().hex}{secrets.token_hex(4)}"
        while reference in self.state["refs"]:
            reference = f"pres_{uuid.uuid4().hex}{secrets.token_hex(4)}"

        material = self._material_for_sequence_locked(stratum, sequence)
        assignment = {
            "assignment": assignment_id,
            "assignment_id": assignment_id,
            "reference": reference,
            "presentation_ref": reference,
            "trial": trial,
            "stratum": stratum_id,
            "sequence": sequence,
            "site": site,
            "participant": participant,
            "request": data["request"],
            "status": ALLOCATED,
            "state": ALLOCATED,
            "counts_against_quota": True,
            "created_at": at,
            "shown_at": None,
            "returned_at": None,
            "terminal_state": None,
            "frozen": False,
            "conflict": None,
            "reports": [],
            "history": [{"at": at, "event": ALLOCATED, "site": site, "request": data["request"]}],
            "material": material,
        }
        trial_obj["assignments"].append(assignment)
        stratum["assignment_ids"].append(assignment_id)
        trial_obj.setdefault("participants", {}).setdefault(participant, []).append(assignment_id)
        self.state["refs"][reference] = {"trial": trial, "assignment": assignment_id}

        result = self._assignment_decision_locked(
            trial_obj, assignment, decision="allocated", duplicate=False
        )
        result["loads_after"] = self._sequence_loads_locked(stratum)
        return result

    def _assert_site_open_locked(self, stratum: Mapping[str, Any], site: str, at: Any) -> None:
        if site not in stratum.get("sites", []):
            raise SiteUnavailableError(
                "站点不在该组的可办站点范围内",
                details={"site": site, "allowed_sites": stratum.get("sites", [])},
            )
        windows = stratum.get("site_windows", {}).get(site, None)
        if windows is None:
            return
        if not windows:
            raise SiteUnavailableError(
                "站点没有可办时段", details={"site": site, "site_status": "unavailable"}
            )
        current = at if at is not None else self._clock()
        for start, end in windows:
            if _time_in_window(current, start, end):
                return
        starts = [w[0] for w in windows]
        if all(isinstance(s, (int, float)) and isinstance(current, (int, float)) and current < s for s in starts):
            status = "not_open_yet"
            message = "站点尚未开场"
        else:
            status = "outside_service_window"
            message = "当前不在站点可办时段"
        raise SiteUnavailableError(
            message,
            details={
                "site": site,
                "site_status": status,
                "at": current,
                "windows": windows,
            },
        )

    def _active_participant_assignment_locked(
        self, trial_obj: Mapping[str, Any], participant: str
    ) -> Optional[Dict[str, Any]]:
        ids = trial_obj.get("participants", {}).get(participant, [])
        for assignment_id in reversed(ids):
            assignment = self._get_assignment_by_id_locked(trial_obj, int(assignment_id))
            if assignment is None:
                continue
            if assignment.get("status") != NEVER:
                return assignment
        return None

    def _sequence_loads_locked(self, stratum: Mapping[str, Any]) -> Dict[str, int]:
        loads = {seq: 0 for seq in stratum["sequences"]}
        for assignment_id in stratum.get("assignment_ids", []):
            assignment = self._find_assignment_in_stratum_locked(stratum, int(assignment_id))
            if assignment is None:
                continue
            if assignment.get("status") != NEVER:
                seq = assignment.get("sequence")
                if seq in loads:
                    loads[seq] += 1
        return loads

    def _choose_sequence_locked(
        self, stratum: Mapping[str, Any]
    ) -> Tuple[Optional[str], Dict[str, int]]:
        loads: Dict[str, int] = {seq: 0 for seq in stratum["sequences"]}
        for assignment_id in stratum.get("assignment_ids", []):
            located = self._find_assignment_in_stratum_locked(stratum, int(assignment_id))
            if located is None:
                continue
            if located.get("status") != NEVER:
                loads[located["sequence"]] += 1

        tie_index = {seq: index for index, seq in enumerate(stratum.get("tie", list(stratum["sequences"])))}
        candidates: List[Tuple[int, int, int, str]] = []
        for index, (seq, config) in enumerate(stratum["sequences"].items()):
            if config.get("paused"):
                continue
            if loads[seq] >= config["cap"]:
                continue
            candidates.append((loads[seq], tie_index.get(seq, 10**9), index, seq))
        if not candidates:
            return None, loads
        candidates.sort()
        return candidates[0][3], loads

    def _material_for_sequence_locked(self, stratum: Mapping[str, Any], sequence: str) -> Dict[str, Any]:
        materials = stratum.get("materials") or {}
        material = materials.get(sequence)
        if material is None:
            return default_material(stratum.get("trial", ""), stratum["id"], sequence)
        if not isinstance(material, Mapping):
            return {"description": str(material)}
        return _deep(dict(material))

    def _assignment_decision_locked(
        self,
        trial_obj: Mapping[str, Any],
        assignment: Mapping[str, Any],
        *,
        decision: str,
        duplicate: bool,
    ) -> Dict[str, Any]:
        stratum = trial_obj["strata"][assignment["stratum"]]
        sequence_config = stratum["sequences"][assignment["sequence"]]
        result = {
            "ok": True,
            "decision": decision,
            "duplicate": duplicate,
            "new_assignment": not duplicate and decision == "allocated",
            "trial": assignment["trial"],
            "stratum": assignment["stratum"],
            "assignment": assignment["assignment"],
            "assignment_id": assignment["assignment_id"],
            "presentation_ref": assignment["presentation_ref"],
            "reference": assignment["reference"],
            "sequence": assignment["sequence"],
            "site": assignment["site"],
            "participant": assignment["participant"],
            "request": assignment.get("request"),
            "status": assignment["status"],
            "state": assignment["status"],
            "frozen": bool(assignment.get("frozen")),
            "material_paused": bool(sequence_config.get("paused")),
            "material": _deep(assignment.get("material") or {}),
            "public": self.public_reference_view(assignment, stratum),
        }
        if assignment.get("conflict"):
            result["conflict"] = _deep(assignment["conflict"])
        return result

    def public_reference_view(
        self, assignment: Mapping[str, Any], stratum: Optional[Mapping[str, Any]] = None
    ) -> Dict[str, Any]:
        """Return only what the owning reception site normally sees."""

        paused = False
        if stratum is not None:
            paused = bool(stratum.get("sequences", {}).get(assignment["sequence"], {}).get("paused"))
        status = assignment["status"]
        return {
            "presentation_ref": assignment["presentation_ref"],
            "reference_entry": self.entry_points["reference"].format(
                reference=assignment["presentation_ref"]
            ),
            "material": _deep(assignment.get("material") or {}),
            "status": status,
            "material_paused": paused,
            "presentation_allowed": status == ALLOCATED and not paused,
            "entry": self.entry_points["service"],
            "actions": {
                "show": self.entry_points["presentations"],
                "return_slot": self.entry_points["returns"],
                "query": self.entry_points["site_references"].format(site=assignment["site"]),
            },
        }

    # ------------------------------------------------------------------
    # Assignment lookup
    # ------------------------------------------------------------------
    def _get_assignment_by_id_locked(
        self, trial_obj: Mapping[str, Any], assignment_id: int
    ) -> Optional[Dict[str, Any]]:
        assignments = trial_obj.get("assignments", [])
        index = assignment_id - 1
        if 0 <= index < len(assignments):
            candidate = assignments[index]
            if int(candidate.get("assignment", -1)) == assignment_id:
                return candidate
        for assignment in assignments:
            if int(assignment.get("assignment", -1)) == assignment_id:
                return assignment
        return None

    def _find_assignment_in_stratum_locked(
        self, stratum: Mapping[str, Any], assignment_id: int
    ) -> Optional[Dict[str, Any]]:
        trial_id = stratum.get("trial") or stratum.get("_trial_id")
        if trial_id and trial_id in self.state["trials"]:
            trial_obj = self.state["trials"][trial_id]
            assignment = self._get_assignment_by_id_locked(trial_obj, assignment_id)
            if assignment and assignment.get("stratum") == stratum.get("id"):
                return assignment
        # Fallback scan.
        return self._find_assignment_any_trial_locked(assignment_id, expected_stratum=stratum.get("id"))

    def _find_assignment_any_trial_locked(
        self,
        assignment_id: Any,
        *,
        expected_trial: Optional[str] = None,
        expected_stratum: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        assignment_id_int = int(assignment_id)
        for trial_id, trial_obj in self.state["trials"].items():
            if expected_trial is not None and trial_id != expected_trial:
                continue
            assignment = self._get_assignment_by_id_locked(trial_obj, assignment_id_int)
            if assignment is not None:
                if expected_stratum is not None and assignment.get("stratum") != expected_stratum:
                    continue
                return assignment
        return None

    def _resolve_assignment_locked(
        self, data: Mapping[str, Any]
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        trial = _nonempty_id(_first(data, ("trial", "trial_id", "experiment")))
        assignment_id = _first(data, ("assignment", "assignment_id", "id", "slot"))
        reference = _nonempty_id(_first(data, ("reference", "presentation_ref", "ref", "token")))

        assignment: Optional[Dict[str, Any]] = None
        trial_id: Optional[str] = trial
        if reference:
            ref_info = self.state["refs"].get(reference)
            if ref_info is None:
                raise UnknownAssignmentError(details={"reference": reference})
            trial_id = ref_info["trial"]
            assignment_id = ref_info["assignment"]
        if trial_id is None and assignment_id is not None:
            assignment = self._find_assignment_any_trial_locked(assignment_id)
            if assignment is not None:
                trial_id = assignment["trial"]
        elif trial_id is not None and assignment_id is not None:
            trial_obj = self.state["trials"].get(trial_id)
            if trial_obj is None:
                raise UnknownTrialError(details={"trial": trial_id})
            try:
                numeric_id = int(assignment_id)
            except (TypeError, ValueError):
                numeric_id = -1
            assignment = self._get_assignment_by_id_locked(trial_obj, numeric_id)
        if assignment is None and assignment_id is not None:
            try:
                assignment = self._find_assignment_any_trial_locked(
                    assignment_id, expected_trial=trial_id
                )
            except (TypeError, ValueError):
                assignment = None
        if assignment is None:
            raise UnknownAssignmentError(
                details={"trial": trial, "assignment": assignment_id, "reference": reference}
            )
        trial_id = assignment["trial"]
        trial_obj = self.state["trials"][trial_id]
        stratum = trial_obj["strata"][assignment["stratum"]]

        site = _nonempty_id(_first(data, ("site", "site_id", "reported_site")))
        if site and site != assignment.get("site"):
            raise SiteMismatchError(
                details={"assignment": assignment["assignment"], "owning_site": assignment.get("site"), "reported_site": site}
            )
        return trial_obj, stratum, assignment

    def _terminal_call_data(
        self, args: Tuple[Any, ...], kwargs: Dict[str, Any], *, with_state: bool
    ) -> Dict[str, Any]:
        """Accept both ``(trial, assignment, state)`` and ``(assignment, state)``."""

        if args and isinstance(args[0], Mapping):
            data = dict(args[0])
            data.update(kwargs)
            return data

        data: Dict[str, Any] = {}
        if with_state:
            state_names = {
                "never",
                "never_presented",
                "not_presented",
                "not_started",
                "unknown",
                "unprovable",
                "presented",
                "shown",
                "exited",
                "completed",
            }
            second_is_state = (
                len(args) >= 2
                and isinstance(args[1], str)
                and args[1].strip().lower().replace("-", "_") in state_names
            )
            short_form = second_is_state and (
                (len(args) == 2 and not kwargs.get("trial"))
                or (isinstance(args[0], int) and not isinstance(args[1], int))
            )
            if short_form:
                data["assignment"] = args[0]
                data["state"] = args[1]
                if len(args) >= 3:
                    data["at"] = args[2]
            else:
                names = ["trial", "assignment", "state", "at"]
                for index, name in enumerate(names):
                    if index < len(args):
                        data[name] = args[index]
        else:
            if len(args) == 1 and not kwargs.get("trial"):
                value = args[0]
                if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
                    data["assignment"] = value
                else:
                    data["reference"] = value
            else:
                names = ["trial", "assignment", "at"]
                for index, name in enumerate(names):
                    if index < len(args):
                        data[name] = args[index]
        data.update(kwargs)
        return data

    # ------------------------------------------------------------------
    # Presentation and terminal reports
    # ------------------------------------------------------------------
    def show(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = self._terminal_call_data(args, kwargs, with_state=False)
        at = _first(data, ("at", "now", "shown_at", "received_at"))
        if at is None:
            at = self._clock()
        data["at"] = at
        with self._lock:
            trial_obj, stratum, assignment = self._resolve_assignment_locked(data)
            if assignment["status"] == FROZEN:
                self._append_report_locked(assignment, "show", data, at, note="frozen_ignored")
                result = self._assignment_decision_locked(trial_obj, assignment, decision="frozen", duplicate=True)
                result["message"] = "该名额存在冲突并已冻结，等待负责人确认"
                self._save_locked()
                return result

            if assignment["status"] == SHOWN:
                self._append_report_locked(assignment, "show", data, at, note="duplicate_same_state")
                result = self._assignment_decision_locked(trial_obj, assignment, decision="already_shown", duplicate=True)
                self._save_locked()
                return result

            if assignment["status"] == NEVER:
                result = self._freeze_conflict_locked(
                    trial_obj,
                    stratum,
                    assignment,
                    incoming_kind="show",
                    incoming_state=SHOWN,
                    data=data,
                    at=at,
                )
                self._save_locked()
                return result

            paused = bool(stratum["sequences"][assignment["sequence"]].get("paused"))
            assignment["status"] = SHOWN
            assignment["state"] = SHOWN
            assignment["shown_at"] = at
            assignment["terminal_state"] = SHOWN
            assignment["counts_against_quota"] = True
            if paused:
                assignment["shown_after_pause"] = True
            assignment.setdefault("history", []).append(
                {"at": at, "event": SHOWN, "site": data.get("site"), "after_pause": paused}
            )
            self._append_report_locked(assignment, "show", data, at, save_history=False)
            result = self._assignment_decision_locked(trial_obj, assignment, decision="presented", duplicate=False)
            if paused:
                result["warning"] = "presentation_reported_after_material_pause"
            self._save_locked()
            return result

    confirm_presentation = show
    confirm_presented = show
    mark_shown = show
    report_show = show
    report_presentation = show
    record_show = show
    present = show
    presentation = show

    def return_slot(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = self._terminal_call_data(args, kwargs, with_state=True)
        at = _first(data, ("at", "now", "returned_at", "received_at"))
        if at is None:
            at = self._clock()
        data["at"] = at
        raw_state = _nonempty_id(_first(data, ("state", "terminal_state", "status", "outcome")))
        if raw_state is None:
            raise MissingInformationError("return_slot 需要 state", details={"missing": ["state"]})
        normalized_state = self._normalize_terminal_state(raw_state)
        data["normalized_state"] = normalized_state

        with self._lock:
            trial_obj, stratum, assignment = self._resolve_assignment_locked(data)

            if normalized_state == "exited":
                self._append_report_locked(assignment, "return_slot", data, at)
                if assignment["status"] != SHOWN:
                    raise InvalidTerminalStateError(
                        "只有已呈现记录可以登记退出终态",
                        details={"assignment": assignment["assignment"], "status": assignment["status"]},
                    )
                assignment["exited_at"] = at
                assignment["exit_state"] = "exited"
                assignment.setdefault("history", []).append({"at": at, "event": "exited"})
                result = self._assignment_decision_locked(trial_obj, assignment, decision="exit_recorded", duplicate=False)
                self._save_locked()
                return result

            if normalized_state == NOT_STARTED:
                if assignment["status"] in TERMINAL_OK_STATUSES:
                    result = self._assignment_decision_locked(
                        trial_obj, assignment, decision="definitive_state_retained", duplicate=True
                    )
                    result["warning"] = "已有确定终态，迟到的尚未开场说明不改变事实"
                    self._save_locked()
                    return result
                if assignment["status"] == FROZEN:
                    result = self._assignment_decision_locked(trial_obj, assignment, decision="frozen", duplicate=True)
                    self._save_locked()
                    return result
                assignment["status"] = NOT_STARTED
                assignment["state"] = NOT_STARTED
                assignment["not_started_at"] = at
                assignment["terminal_state"] = None
                assignment["counts_against_quota"] = True
                assignment.setdefault("history", []).append({"at": at, "event": NOT_STARTED})
                self._append_report_locked(assignment, "return_slot", data, at, save_history=False)
                result = self._assignment_decision_locked(
                    trial_obj, assignment, decision="not_started_recorded", duplicate=False
                )
                result["message"] = "站点/呈现尚未开始，名额仍保留，需后续呈现或从未呈现确认"
                self._save_locked()
                return result

            if normalized_state == UNKNOWN:
                if assignment["status"] in TERMINAL_OK_STATUSES:
                    self._append_report_locked(assignment, "return_slot", data, at, note="uncertain_after_definitive")
                    result = self._assignment_decision_locked(
                        trial_obj, assignment, decision="definitive_state_retained", duplicate=True
                    )
                    result["warning"] = "已存在确定终态，迟到的 unknown 不改变事实"
                    self._save_locked()
                    return result
                if assignment["status"] == FROZEN:
                    self._append_report_locked(assignment, "return_slot", data, at, note="frozen")
                    result = self._assignment_decision_locked(trial_obj, assignment, decision="frozen", duplicate=True)
                    self._save_locked()
                    return result
                assignment["status"] = UNKNOWN
                assignment["state"] = UNKNOWN
                assignment["unknown_at"] = at
                assignment["terminal_state"] = None
                assignment["counts_against_quota"] = True
                assignment.setdefault("history", []).append({"at": at, "event": UNKNOWN})
                self._append_report_locked(assignment, "return_slot", data, at, save_history=False)
                result = self._assignment_decision_locked(trial_obj, assignment, decision="uncertain_recorded", duplicate=False)
                result["message"] = "暂无法证明未呈现，名额继续作为可能呈现的预留"
                self._save_locked()
                return result

            if normalized_state == NEVER:
                if assignment["status"] == NEVER:
                    self._append_report_locked(assignment, "return_slot", data, at, note="duplicate_same_state")
                    result = self._assignment_decision_locked(trial_obj, assignment, decision="already_released", duplicate=True)
                    self._save_locked()
                    return result
                if assignment["status"] == SHOWN:
                    result = self._freeze_conflict_locked(
                        trial_obj,
                        stratum,
                        assignment,
                        incoming_kind="return_slot",
                        incoming_state=NEVER,
                        data=data,
                        at=at,
                    )
                    self._save_locked()
                    return result
                if assignment["status"] == FROZEN:
                    self._append_report_locked(assignment, "return_slot", data, at, note="frozen")
                    result = self._assignment_decision_locked(trial_obj, assignment, decision="frozen", duplicate=True)
                    self._save_locked()
                    return result

                assignment["status"] = NEVER
                assignment["state"] = NEVER
                assignment["returned_at"] = at
                assignment["never_at"] = at
                assignment["terminal_state"] = NEVER
                assignment["counts_against_quota"] = False
                assignment["released"] = True
                assignment.setdefault("history", []).append({"at": at, "event": NEVER, "released": True})
                self._append_report_locked(assignment, "return_slot", data, at, save_history=False)
                result = self._assignment_decision_locked(trial_obj, assignment, decision="released", duplicate=False)
                result["released"] = True
                result["message"] = "已确认从未呈现，名额可重新安排"
                self._save_locked()
                return result

            if normalized_state == SHOWN:
                # Treat a presented terminal report exactly like show.
                return self.show(dict(data), at=at)

            raise InvalidTerminalStateError(f"不支持的终态：{raw_state}")

    report_terminal = return_slot
    report_terminal_state = return_slot
    submit_terminal_state = return_slot
    terminal_state = return_slot
    return_assignment = return_slot
    return_assignment_slot = return_slot
    release_slot = return_slot
    complete = return_slot
    finish = return_slot

    def exit_participant(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        if (
            args
            and not (args and isinstance(args[0], Mapping))
            and len(args) >= 2
            and isinstance(args[1], str)
            and not args[1].isdigit()
            and not args[1].startswith("pres_")
        ):
            data = {"trial": args[0], "participant": args[1]}
            if len(args) >= 3:
                data["at"] = args[2]
            data.update(kwargs)
        else:
            data = _call_data(args, kwargs, ["trial", "assignment", "at"])
        participant = _nonempty_id(_first(data, ("participant", "participant_id", "subject")))
        if data.get("assignment") is None and participant:
            trial = _nonempty_id(data.get("trial"))
            with self._lock:
                trial_obj = self.state["trials"].get(trial) if trial else None
                if trial_obj is None:
                    raise UnknownTrialError(details={"trial": trial})
                assignment = self._active_participant_assignment_locked(trial_obj, participant)
                if assignment is None:
                    raise UnknownAssignmentError(
                        "找不到该参与者的有效分配",
                        details={"trial": trial, "participant": participant},
                    )
                data["assignment"] = assignment["assignment"]
        data["state"] = "exited"
        return self.return_slot(data)

    exit = exit_participant
    record_exit = exit_participant
    participant_exit = exit_participant
    record_participant_exit = exit_participant

    def _normalize_terminal_state(self, raw: str) -> str:
        text = str(raw).strip().lower().replace("-", "_")
        if text in NEVER_ALIASES:
            return NEVER
        if text in NOT_STARTED_ALIASES:
            return NOT_STARTED
        if text in UNKNOWN_ALIASES:
            return UNKNOWN
        if text in SHOWN_ALIASES:
            return SHOWN
        if text in EXITED_ALIASES:
            return "exited"
        raise InvalidTerminalStateError(
            "state 只接受 never、unknown（以及兼容的 presented/exited）",
            details={"state": raw},
        )

    def _append_report_locked(
        self,
        assignment: Dict[str, Any],
        kind: str,
        data: Mapping[str, Any],
        at: Any,
        *,
        note: Optional[str] = None,
        save_history: bool = True,
    ) -> None:
        report = {
            "kind": kind,
            "at": at,
            "site": data.get("site"),
            "request": data.get("request") or data.get("delivery_id"),
            "state": data.get("state"),
            "note": note,
        }
        assignment.setdefault("reports", []).append(report)
        if save_history:
            assignment.setdefault("history", []).append({"at": at, "event": kind, "note": note})

    def _freeze_conflict_locked(
        self,
        trial_obj: Mapping[str, Any],
        stratum: Mapping[str, Any],
        assignment: Dict[str, Any],
        *,
        incoming_kind: str,
        incoming_state: str,
        data: Mapping[str, Any],
        at: Any,
    ) -> Dict[str, Any]:
        previous_state = assignment.get("status")
        conflict = {
            "reason": "conflicting_terminal_state",
            "acknowledged_state": previous_state,
            "incoming_kind": incoming_kind,
            "incoming_state": incoming_state,
            "at": at,
            "site": data.get("site") or assignment.get("site"),
            "instruction": "freeze_this_slot_and_wait_for_owner_confirmation",
        }
        assignment["status"] = FROZEN
        assignment["state"] = FROZEN
        assignment["frozen"] = True
        assignment["frozen_at"] = at
        assignment["counts_against_quota"] = True
        assignment["released"] = False
        assignment["conflict"] = conflict
        assignment.setdefault("history", []).append(
            {"at": at, "event": FROZEN, "conflict": conflict}
        )
        self._append_report_locked(assignment, incoming_kind, data, at, note="conflicting_state_frozen", save_history=False)
        result = self._assignment_decision_locked(trial_obj, assignment, decision="conflict_frozen", duplicate=False)
        result["frozen"] = True
        result["message"] = "迟到终态与已答复状态冲突；名额已冻结并交负责人确认，未形成新的剩余"
        return result

    def resolve_conflict(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Operator-only manual resolution of a frozen assignment."""

        data = _call_data(args, kwargs, ["trial", "assignment", "resolution"])
        at = _first(data, ("at", "now", "resolved_at")) or self._clock()
        resolution = _nonempty_id(_first(data, ("resolution", "decision", "final_state", "state")))
        if resolution is None:
            raise MissingInformationError("resolve_conflict 需要 resolution")
        normalized = self._normalize_terminal_state(resolution)
        with self._lock:
            trial_obj, stratum, assignment = self._resolve_assignment_locked(data)
            if assignment["status"] != FROZEN:
                return self._assignment_decision_locked(trial_obj, assignment, decision="not_frozen", duplicate=True)
            assignment["resolved_by"] = _first(data, ("operator", "owner", "resolved_by")) or "responsible-operator"
            assignment["resolved_at"] = at
            assignment["resolution_note"] = _first(data, ("note", "comment"))
            assignment["conflict"]["resolution"] = normalized
            if normalized == NEVER:
                assignment["status"] = NEVER
                assignment["state"] = NEVER
                assignment["terminal_state"] = NEVER
                assignment["counts_against_quota"] = False
                assignment["released"] = True
            elif normalized == SHOWN:
                assignment["status"] = SHOWN
                assignment["state"] = SHOWN
                assignment["terminal_state"] = SHOWN
                assignment["counts_against_quota"] = True
                assignment["shown_at"] = assignment.get("shown_at") or at
            else:
                raise InvalidTerminalStateError("负责人只能裁定为 shown/presented 或 never")
            assignment["frozen"] = False
            assignment.setdefault("history", []).append({"at": at, "event": "owner_resolved", "state": normalized})
            result = self._assignment_decision_locked(trial_obj, assignment, decision="conflict_resolved", duplicate=False)
            self._save_locked()
            return result

    # ------------------------------------------------------------------
    # Pause / end
    # ------------------------------------------------------------------
    def pause_sequence(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = _call_data(args, kwargs, ["trial", "sequence", "at"])
        trial = _nonempty_id(_first(data, ("trial", "trial_id")))
        sequence = _nonempty_id(_first(data, ("sequence", "sequence_id", "material", "material_set")))
        stratum_filter = _nonempty_id(_first(data, ("stratum", "group")))
        at = _first(data, ("at", "now", "paused_at")) or self._clock()
        if not trial or not sequence:
            raise MissingInformationError("pause 需要 trial 和 sequence")
        with self._lock:
            trial_obj = self.state["trials"].get(trial)
            if trial_obj is None:
                raise UnknownTrialError(details={"trial": trial})
            updated_strata: List[str] = []
            affected_assignments: List[int] = []
            for stratum_id, stratum in trial_obj["strata"].items():
                if stratum_filter and stratum_id != stratum_filter:
                    continue
                target_sequence = sequence
                config = stratum["sequences"].get(target_sequence)
                if config is None:
                    for material_sequence, material in (stratum.get("materials") or {}).items():
                        material_id = None
                        if isinstance(material, Mapping):
                            material_id = _first(material, ("id", "material_id", "material_set"))
                        if sequence in {material_sequence, material_id}:
                            target_sequence = material_sequence
                            config = stratum["sequences"].get(target_sequence)
                            break
                if config is None:
                    continue
                config["paused"] = True
                config["paused_at"] = at
                config["pause_reason"] = _first(data, ("reason",))
                updated_strata.append(stratum_id)
                for assignment_id in stratum["assignment_ids"]:
                    assignment = self._get_assignment_by_id_locked(trial_obj, int(assignment_id))
                    if assignment and assignment["sequence"] == target_sequence:
                        affected_assignments.append(int(assignment_id))
                        if assignment["status"] in {ALLOCATED, NOT_STARTED}:
                            assignment.setdefault("history", []).append(
                                {"at": at, "event": "material_paused_unstarted"}
                            )
            if not updated_strata:
                raise UnknownSequenceError(
                    details={"trial": trial, "sequence": sequence, "stratum": stratum_filter}
                )
            result = {
                "ok": True,
                "decision": "sequence_paused",
                "trial": trial,
                "sequence": sequence,
                "strata": updated_strata,
                "affected_assignments": affected_assignments,
                "already_presented_records_preserved": True,
            }
            self._save_locked()
            return result

    pause = pause_sequence
    pause_material = pause_sequence
    pause_material_set = pause_sequence
    deactivate_sequence = pause_sequence
    deactivate_material = pause_sequence

    def end_stratum(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = _call_data(args, kwargs, ["trial", "stratum", "at"])
        trial = _nonempty_id(_first(data, ("trial", "trial_id")))
        stratum_id = _nonempty_id(_first(data, ("stratum", "group", "stratum_id", "group_id")))
        at = _first(data, ("at", "now", "ended_at")) or self._clock()
        if not trial or not stratum_id:
            raise MissingInformationError("end 需要 trial 和 stratum")
        with self._lock:
            trial_obj = self.state["trials"].get(trial)
            if trial_obj is None:
                raise UnknownTrialError(details={"trial": trial})
            stratum = trial_obj["strata"].get(stratum_id)
            if stratum is None:
                raise UnknownStratumError(details={"trial": trial, "stratum": stratum_id})
            already = bool(stratum.get("reception_ended"))
            if not already:
                stratum["reception_ended"] = True
                stratum["ended_at"] = at
                stratum["end_details"] = {k: v for k, v in data.items() if k not in {"trial", "stratum", "at", "now"}}
            readiness = self._stratum_readiness_locked(trial_obj, stratum)
            result = {
                "ok": True,
                "decision": "stratum_ended" if not already else "stratum_already_ended",
                "trial": trial,
                "stratum": stratum_id,
                "ended_at": stratum.get("ended_at"),
                "already_ended": already,
                **readiness,
            }
            self._save_locked()
            return result

    end = end_stratum
    end_group = end_stratum
    close_group = end_stratum
    finish_stratum = end_stratum
    close_stratum = end_stratum

    # ------------------------------------------------------------------
    # Readiness / reveal
    # ------------------------------------------------------------------
    def _stratum_readiness_locked(
        self, trial_obj: Mapping[str, Any], stratum: Mapping[str, Any]
    ) -> Dict[str, Any]:
        pending: List[Dict[str, Any]] = []
        missing_counts: Dict[str, int] = {}
        status_counts: Dict[str, int] = {}
        sequence_counts: Dict[str, Dict[str, int]] = {}

        for seq, config in stratum["sequences"].items():
            sequence_counts[seq] = {
                "cap": int(config["cap"]),
                "occupying": 0,
                "presented": 0,
                "never": 0,
                "pending": 0,
            }

        for assignment_id in stratum.get("assignment_ids", []):
            assignment = self._get_assignment_by_id_locked(trial_obj, int(assignment_id))
            if assignment is None:
                continue
            status = assignment["status"]
            status_counts[status] = status_counts.get(status, 0) + 1
            seq = assignment["sequence"]
            bucket = sequence_counts.setdefault(
                seq, {"cap": stratum["sequences"][seq]["cap"], "occupying": 0, "presented": 0, "never": 0, "pending": 0}
            )
            if status == NEVER:
                bucket["never"] += 1
            else:
                bucket["occupying"] += 1
            if status == SHOWN:
                bucket["presented"] += 1
            if status in {ALLOCATED, NOT_STARTED, PAUSED}:
                needed_code = "presentation_confirmation"
                accepted = ["show", "return_slot:never"]
                needed_label = "需要呈现确认：已呈现请报 show，从未呈现请报 return_slot(never)"
                pending.append(
                    {
                        "assignment": assignment["assignment"],
                        "reference": assignment["reference"],
                        "site": assignment["site"],
                        "current_state": status,
                        "needed": needed_code,
                        "needed_terminal_state": needed_code,
                        "accepted_reports": accepted,
                        "needed_label": needed_label,
                    }
                )
                missing_counts[needed_code] = missing_counts.get(needed_code, 0) + 1
                bucket["pending"] += 1
            elif status == UNKNOWN:
                needed_code = "definitive_terminal_state"
                pending.append(
                    {
                        "assignment": assignment["assignment"],
                        "reference": assignment["reference"],
                        "site": assignment["site"],
                        "current_state": UNKNOWN,
                        "needed": needed_code,
                        "needed_terminal_state": needed_code,
                        "accepted_reports": ["show/presented", "return_slot:never"],
                        "needed_label": "unknown 只是暂无法证明，仍需确定的呈现或从未呈现终态",
                    }
                )
                missing_counts[needed_code] = missing_counts.get(needed_code, 0) + 1
                bucket["pending"] += 1
            elif status == FROZEN:
                needed_code = "owner_conflict_resolution"
                pending.append(
                    {
                        "assignment": assignment["assignment"],
                        "reference": assignment["reference"],
                        "site": assignment["site"],
                        "current_state": FROZEN,
                        "needed": needed_code,
                        "needed_terminal_state": needed_code,
                        "accepted_reports": ["operator resolve_conflict: shown", "operator resolve_conflict: never"],
                        "needed_label": "终态冲突已冻结，需要负责人核验后裁定",
                    }
                )
                missing_counts[needed_code] = missing_counts.get(needed_code, 0) + 1
                bucket["pending"] += 1

        for values in sequence_counts.values():
            values["remaining"] = max(0, int(values["cap"]) - int(values["occupying"]))
            values["available"] = values["remaining"]
        final_ready = not pending
        quota_complete = all(values["occupying"] >= values["cap"] for values in sequence_counts.values())
        return {
            "final": final_ready,
            "ready": final_ready,
            "closed": final_ready,
            "reception_ended": bool(stratum.get("reception_ended")),
            "pending_count": len(pending),
            "pending": pending,
            "missing_terminal_states": missing_counts,
            "missing": pending,
            "status_counts": status_counts,
            "sequence_counts": sequence_counts,
            "quota_complete": quota_complete,
        }

    def reveal(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = _call_data(args, kwargs, ["trial", "stratum", "analyst"])
        trial = _nonempty_id(_first(data, ("trial", "trial_id")))
        stratum_id = _nonempty_id(_first(data, ("stratum", "group", "stratum_id", "group_id")))
        analyst = _nonempty_id(_first(data, ("analyst", "analyst_id", "requester", "actor")))
        authorized = data.get("authorized", None)
        at = _first(data, ("at", "now", "revealed_at"))
        if at is None:
            at = self._clock()

        if not trial:
            raise MissingInformationError("reveal 需要 trial")
        with self._lock:
            trial_obj = self.state["trials"].get(trial)
            if trial_obj is None:
                raise UnknownTrialError(details={"trial": trial})

            if not stratum_id:
                return self._reveal_trial_locked(trial_obj, analyst, authorized, at, data)

            stratum = trial_obj["strata"].get(stratum_id)
            if stratum is None:
                raise UnknownStratumError(details={"trial": trial, "stratum": stratum_id})
            return self._reveal_stratum_locked(trial_obj, stratum, analyst, authorized, at, data)

    unblind = reveal
    get_reveal = reveal
    request_reveal = reveal
    get_reveal_view = reveal
    reveal_view = reveal

    def _assert_analyst_authorized_locked(
        self, stratum: Mapping[str, Any], analyst: Optional[str], authorized: Any
    ) -> None:
        if authorized is False:
            raise UnauthorizedAnalystError(details={"analyst": analyst})
        allowed = stratum.get("analysts") or []
        if allowed and (analyst is None or analyst not in allowed) and authorized is not True:
            raise UnauthorizedAnalystError(
                "分析方不在该组授权名单中",
                details={"analyst": analyst, "authorized_analysts": allowed},
            )

    def _assert_reveal_time_locked(self, stratum: Mapping[str, Any], at: Any) -> None:
        reveal_at = stratum.get("reveal_at")
        if reveal_at is None:
            return
        current = at if at is not None else self._clock()
        try:
            if current < reveal_at:
                raise RevealNotDueError(details={"reveal_at": reveal_at, "at": current})
        except TypeError:
            # If formats differ, do not accidentally reveal early.
            raise RevealNotDueError(details={"reveal_at": reveal_at, "at": current})

    def _reveal_trial_locked(
        self,
        trial_obj: Mapping[str, Any],
        analyst: Optional[str],
        authorized: Any,
        at: Any,
        data: Mapping[str, Any],
    ) -> Dict[str, Any]:
        strata_views: Dict[str, Any] = {}
        ready: Dict[str, Any] = {}
        blocked: Dict[str, Any] = {}
        for stratum_id, stratum in trial_obj["strata"].items():
            try:
                view = self._reveal_stratum_locked(
                    trial_obj, stratum, analyst, authorized, at, data, audit=False
                )
            except MiddlewareError as exc:
                view = {"ok": False, **exc.to_dict(), "stratum": stratum_id}
            strata_views[stratum_id] = view
            if view.get("final"):
                ready[stratum_id] = view
            else:
                blocked[stratum_id] = {
                    key: view.get(key)
                    for key in ("status", "final", "ready", "missing_terminal_states", "pending_count", "error")
                }
        result = {
            "ok": True,
            "decision": "trial_reveal_scoped",
            "trial": trial_obj["id"],
            "scope": "trial",
            "analyst": analyst,
            "at": at,
            "strata": strata_views,
            "ready_strata": list(ready),
            "blocked_strata": blocked,
            "sequences": {sid: view.get("sequences", {}) for sid, view in ready.items()},
        }
        trial_obj.setdefault("revelations", []).append(
            {"at": at, "analyst": analyst, "scope": "trial", "ready_strata": list(ready)}
        )
        self._save_locked()
        return result

    def _reveal_stratum_locked(
        self,
        trial_obj: Mapping[str, Any],
        stratum: Mapping[str, Any],
        analyst: Optional[str],
        authorized: Any,
        at: Any,
        data: Mapping[str, Any],
        *,
        audit: bool = True,
    ) -> Dict[str, Any]:
        self._assert_analyst_authorized_locked(stratum, analyst, authorized)
        self._assert_reveal_time_locked(stratum, at)
        if not stratum.get("reception_ended") and not data.get("allow_before_end"):
            raise StratumNotEndedError(details={"trial": trial_obj["id"], "stratum": stratum["id"]})

        readiness = self._stratum_readiness_locked(trial_obj, stratum)
        closed_mapping: Dict[str, str] = {}
        presented_mapping: Dict[str, str] = {}
        closed_rows: List[Dict[str, Any]] = []
        analysis_rows: List[Dict[str, Any]] = []

        for assignment_id in stratum.get("assignment_ids", []):
            assignment = self._get_assignment_by_id_locked(trial_obj, int(assignment_id))
            if assignment is None or assignment["status"] not in TERMINAL_OK_STATUSES:
                continue
            aid = str(assignment["assignment"])
            closed_mapping[aid] = assignment["sequence"]
            row = {
                "assignment": assignment["assignment"],
                "presentation_ref": assignment["presentation_ref"],
                "sequence": assignment["sequence"],
                "status": assignment["status"],
                "site": assignment["site"],
                "shown_at": assignment.get("shown_at"),
                "terminal_state": assignment.get("terminal_state"),
            }
            closed_rows.append(row)
            if assignment["status"] == SHOWN:
                presented_mapping[aid] = assignment["sequence"]
                analysis_rows.append({**row, "material": _deep(assignment.get("material"))})

        final = readiness["final"]
        view = {
            "ok": True,
            "trial": trial_obj["id"],
            "stratum": stratum["id"],
            "analyst": analyst,
            "revealed_at": at,
            "scope": "closed_only" if not final else "stratum_final",
            "status": "revealed_final" if final else "blocked_pending_terminal_states",
            "decision": "revealed" if final else "partial_closed_scope",
            "final": final,
            "ready": final,
            "closed": final,
            "partial": not final,
            "reception_ended": readiness["reception_ended"],
            # Compatibility aliases commonly expected by callers/tests.
            "mapping": _deep(closed_mapping),
            "assignment_sequences": _deep(closed_mapping),
            "sequence_by_assignment": _deep(closed_mapping),
            "real_sequences": _deep(closed_mapping if final else {}),
            "reveal": _deep(closed_mapping if final else {}),
            "unblinded": final,
            "can_final_analyze": final,
            "reason": None if final else "unresolved_occupancy",
            "sequences": _deep(closed_mapping),
            "presented_sequences": _deep(presented_mapping),
            "revealed_sequences": _deep(closed_mapping if final else {}),
            "final_sequences": _deep(closed_mapping if final else None),
            "closed_view": {
                "sequences": _deep(closed_mapping),
                "assignments": closed_rows,
            },
            "analysis_rows": analysis_rows,
            "rows": analysis_rows,
            **{k: v for k, v in readiness.items() if k not in {"final", "ready", "closed"}},
        }
        if audit:
            audience = [analyst] if analyst else list(stratum.get("analysts") or [])
            trial_obj.setdefault("revelations", []).append(
                {
                    "at": at,
                    "analyst": analyst,
                    "scope": f"stratum:{stratum['id']}",
                    "final": final,
                    "sequence_count": len(closed_mapping),
                }
            )
            trial_obj.setdefault("outbox", []).append(
                {
                    "id": f"reveal-{trial_obj['id']}-{stratum['id']}-{len(trial_obj.get('outbox', [])) + 1}",
                    "type": "reveal_view",
                    "at": at,
                    "audience": audience,
                    "stratum": stratum["id"],
                    "final": final,
                    "view": _deep(view),
                }
            )
            self._save_locked()
        return view

    # ------------------------------------------------------------------
    # Inspection / site queries
    # ------------------------------------------------------------------
    def inspect(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        data = _call_data(args, kwargs, ["trial", "stratum", "site"])
        trial = _nonempty_id(_first(data, ("trial", "trial_id")))
        stratum_id = _nonempty_id(_first(data, ("stratum", "group")))
        site = _nonempty_id(_first(data, ("site", "site_id")))

        with self._lock:
            if site and not trial and not stratum_id:
                return self.site_references(site)
            if site and trial:
                return self.site_references(site, trial=trial)
            if trial and stratum_id:
                trial_obj = self.state["trials"].get(trial)
                if trial_obj is None:
                    raise UnknownTrialError(details={"trial": trial})
                stratum = trial_obj["strata"].get(stratum_id)
                if stratum is None:
                    raise UnknownStratumError(details={"trial": trial, "stratum": stratum_id})
                return self.inspect_stratum(trial, stratum_id)
            if trial:
                return self.inspect_trial(trial)
            return self.discovery(public=False)

    query = inspect
    status = inspect
    get_state = inspect
    snapshot = inspect

    def inspect_trial(self, trial: str) -> Dict[str, Any]:
        with self._lock:
            trial_obj = self.state["trials"].get(trial)
            if trial_obj is None:
                raise UnknownTrialError(details={"trial": trial})
            return {
                "ok": True,
                "trial": trial,
                "next_assignment": trial_obj["next_assignment"],
                "strata": {
                    sid: {
                        "sites": s["sites"],
                        "tie": s["tie"],
                        "paused_sequences": [q for q, c in s["sequences"].items() if c.get("paused")],
                        "reception_ended": s["reception_ended"],
                        "assignment_count": len(s["assignment_ids"]),
                        "readiness": self._stratum_readiness_locked(trial_obj, s),
                    }
                    for sid, s in trial_obj["strata"].items()
                },
            }

    def inspect_stratum(self, trial: str, stratum_id: str) -> Dict[str, Any]:
        with self._lock:
            trial_obj = self.state["trials"].get(trial)
            if trial_obj is None:
                raise UnknownTrialError(details={"trial": trial})
            stratum = trial_obj["strata"].get(stratum_id)
            if stratum is None:
                raise UnknownStratumError(details={"trial": trial, "stratum": stratum_id})
            readiness = self._stratum_readiness_locked(trial_obj, stratum)
            assignments = []
            for assignment_id in stratum["assignment_ids"]:
                assignment = self._get_assignment_by_id_locked(trial_obj, int(assignment_id))
                if assignment:
                    assignments.append(_deep(assignment))
            sequence_counts = readiness["sequence_counts"]
            return {
                "ok": True,
                "trial": trial,
                "stratum": stratum_id,
                "sites": _deep(stratum["sites"]),
                "tie": _deep(stratum["tie"]),
                "counts": _deep(sequence_counts),
                "loads": {seq: values["occupying"] for seq, values in sequence_counts.items()},
                "presented_counts": {seq: values["presented"] for seq, values in sequence_counts.items()},
                "remaining": {seq: values["remaining"] for seq, values in sequence_counts.items()},
                "available": {seq: values["available"] for seq, values in sequence_counts.items()},
                "sequences": {
                    seq: {
                        "cap": cfg["cap"],
                        "paused": bool(cfg.get("paused")),
                        "paused_at": cfg.get("paused_at"),
                    }
                    for seq, cfg in stratum["sequences"].items()
                },
                "reception_ended": stratum["reception_ended"],
                "ended_at": stratum.get("ended_at"),
                "readiness": {k: v for k, v in readiness.items() if k != "pending"},
                "pending": readiness["pending"],
                "assignments": assignments,
            }

    get_balance = inspect_stratum
    balance = inspect_stratum
    get_quota = inspect_stratum

    def outbox(self, trial: str, *, analyst: Optional[str] = None) -> Dict[str, Any]:
        """Return reveal notifications, optionally filtered by analyst audience."""

        trial = _nonempty_id(trial)
        if not trial:
            raise MissingInformationError("outbox 需要 trial")
        with self._lock:
            trial_obj = self.state["trials"].get(trial)
            if trial_obj is None:
                raise UnknownTrialError(details={"trial": trial})
            messages = _deep(trial_obj.get("outbox", []))
            if analyst:
                messages = [
                    message
                    for message in messages
                    if not message.get("audience") or analyst in message["audience"]
                ]
            return {"ok": True, "trial": trial, "count": len(messages), "messages": messages}

    def site_references(
        self, site: str, *, trial: Optional[str] = None, include_internal: bool = False
    ) -> Dict[str, Any]:
        site = _nonempty_id(site)
        if not site:
            raise MissingInformationError("site 查询需要 site")
        with self._lock:
            references = []
            for trial_id, trial_obj in self.state["trials"].items():
                if trial and trial_id != trial:
                    continue
                for assignment in trial_obj.get("assignments", []):
                    if assignment.get("site") != site:
                        continue
                    stratum = trial_obj["strata"][assignment["stratum"]]
                    view = self.public_reference_view(assignment, stratum)
                    view["trial"] = trial_id
                    view["stratum"] = assignment["stratum"]
                    if include_internal:
                        # Operator/scenario views may use the sequential trial
                        # handle; normal site responses only carry the opaque ref.
                        view["assignment"] = assignment["assignment"]
                    references.append(view)
            return {
                "ok": True,
                "site": site,
                "trial": trial,
                "count": len(references),
                "references": references,
                "entry": self.entry_points["service"],
            }

    def get_reference(self, reference: str, *, site: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            info = self.state["refs"].get(reference)
            if info is None:
                raise UnknownAssignmentError(details={"reference": reference})
            trial_obj = self.state["trials"][info["trial"]]
            assignment = self._get_assignment_by_id_locked(trial_obj, int(info["assignment"]))
            assert assignment is not None
            if site and assignment.get("site") != site:
                raise SiteMismatchError(details={"reference": reference, "site": site})
            stratum = trial_obj["strata"][assignment["stratum"]]
            return self.public_reference_view(assignment, stratum)

    def site_facing_result(
        self, result: Mapping[str, Any], *, requesting_site: Optional[str] = None
    ) -> Dict[str, Any]:
        """Strip internal sequential IDs/sequence labels from a reception result."""

        if not isinstance(result, Mapping) or not result.get("presentation_ref"):
            return dict(result)
        owner = result.get("site")
        site = requesting_site or owner
        if requesting_site and owner and requesting_site != owner:
            return {
                "ok": True,
                "decision": "participant_already_registered_elsewhere",
                "duplicate": True,
                "participant_conflict": True,
                "owning_site": owner,
                "message": "该参与者在本试验已有有效分配；未向当前站点发放新引用",
                "entry": self.entry_points["service"],
            }
        public = dict(result.get("public") or {})
        if not public:
            public = {
                "presentation_ref": result.get("presentation_ref"),
                "material": result.get("material"),
                "status": result.get("status"),
            }
        return {
            "ok": True,
            "decision": result.get("decision"),
            "duplicate": result.get("duplicate", False),
            "idempotent_replay": result.get("idempotent_replay", False),
            **public,
        }

    query_site = site_references
    get_site_references = site_references
    list_site_references = site_references
    list_references = site_references
    site_assignments = site_references
