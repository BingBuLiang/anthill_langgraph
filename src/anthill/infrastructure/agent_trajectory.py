"""Export recorded execution events in order."""

from collections.abc import Iterable
from pathlib import Path

from pydantic import JsonValue

from anthill.infrastructure.export_files import export_target, serialize, write_atomic

TRACE_STEM = "multi_agent_trace"
EVENT_KINDS = frozenset({
    "initialized", "started", "invoked", "delivery", "action", "sent", "closed",
    "agent_failed", "quiescence", "late_return", "retry", "finished", "stopped",
})


def _text(value: JsonValue) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


def _steps(events: Iterable[dict[str, JsonValue]]) -> Iterable[dict[str, JsonValue]]:
    for index, event in enumerate(events, 1):
        kind = event["kind"]
        if kind not in EVENT_KINDS:
            continue
        detail = " · ".join(filter(None, (_text(event.get(key)) for key in (
            "turn", "name", "outcome", "reason_code", "message_id", "request_id",
        ))))
        yield {
            "stage": "execution", "source_sequence": index, "kind": kind,
            "role": event.get("actor", "host"), "detail": detail,
            "recorded_at": _text(event.get("recorded_at")),
        }


def export_agent_trajectory(
    directory: Path, case_id: str, diagnosis_events: Iterable[dict[str, JsonValue]], *, db_path: Path,
) -> Path:
    steps = list(_steps(diagnosis_events))
    for sequence, step in enumerate(steps, 1):
        step["sequence"] = sequence
    directory.mkdir(parents=True, exist_ok=True)
    path = export_target(directory, f"{TRACE_STEM}.json", db_path)
    write_atomic(path, serialize({
        "case_id": case_id,
        "ordering": "recorded_execution_order", "events": steps,
    }))
    return path
