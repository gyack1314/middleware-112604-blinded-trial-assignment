"""JSONL scenario execution helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Union

from .service import AllocationService

try:  # The supplied reader lives at the repository root.
    from scenario_reader import iter_messages as _iter_messages
except ImportError:  # pragma: no cover - fallback for unusual import roots
    def _iter_messages(path: Path, supported: set[str]):
        with Path(path).open(encoding="utf-8") as source:
            for line_number, raw in enumerate(source, 1):
                row = json.loads(raw)
                yield row

MESSAGE_TYPES = {
    "arrive",
    "end",
    "inspect",
    "pause",
    "plan",
    "restart",
    "return_slot",
    "reveal",
    "show",
}


def run_records(
    records: Iterable[Dict[str, Any]],
    service: Optional[AllocationService] = None,
    *,
    state_path: Optional[Union[str, Path]] = None,
) -> tuple[AllocationService, List[Dict[str, Any]]]:
    """Process message dictionaries in arrival order."""

    svc = service or AllocationService(state_path)
    outputs: List[Dict[str, Any]] = []
    for record in records:
        if isinstance(record, (str, bytes, bytearray)):
            raw = record.decode("utf-8") if isinstance(record, (bytes, bytearray)) else record
            record = json.loads(raw)
        outputs.append(svc.dispatch(record))
    return svc, outputs


def run_file(
    path: Union[str, Path],
    service: Optional[AllocationService] = None,
    *,
    state_path: Optional[Union[str, Path]] = None,
    validate_types: bool = True,
) -> tuple[AllocationService, List[Dict[str, Any]]]:
    """Run one JSONL scenario using the repository's ordered reader."""

    scenario_path = Path(path)
    svc = service or AllocationService(state_path)
    supported = set(MESSAGE_TYPES)
    if validate_types:
        try:
            types_path = scenario_path.with_name("message_types.json")
            if types_path.exists():
                supported = set(json.loads(types_path.read_text(encoding="utf-8")))
        except OSError:
            pass
    outputs: List[Dict[str, Any]] = []
    for message in _iter_messages(scenario_path, supported):
        outputs.append(svc.dispatch(message))
    return svc, outputs


def outputs_to_jsonl(outputs: Iterable[Dict[str, Any]]) -> str:
    return "\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in outputs) + "\n"


def run_scenario(
    path: Union[str, Path],
    service: Optional[AllocationService] = None,
    *,
    state_path: Optional[Union[str, Path]] = None,
) -> "ScenarioOutputs":
    """Run a scenario and return its output rows.

    The returned list also carries ``service`` for callers that want to inspect
    final state.
    """

    svc, outputs = run_file(path, service=service, state_path=state_path)
    result = ScenarioOutputs(outputs)
    result.service = svc
    return result


class ScenarioOutputs(list):
    """List of response envelopes with an attached service instance."""

    service: Optional[AllocationService] = None


def simulate(
    records: Iterable[Dict[str, Any]], service: Optional[AllocationService] = None
) -> ScenarioOutputs:
    svc, outputs = run_records(records, service=service)
    result = ScenarioOutputs(outputs)
    result.service = svc
    return result


# Compatibility aliases.
process_file = run_file
simulate_file = run_scenario
run_messages = run_records
process_records = run_records
