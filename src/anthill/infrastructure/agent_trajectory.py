"""Export recorded execution events in order."""

import json
from collections.abc import Iterable
from pathlib import Path

from pydantic import JsonValue

from anthill.infrastructure.export_files import export_target, serialize, write_atomic

TRACE_STEM = "multi_agent_trace"
EVENT_KINDS = frozenset({
    "initialized", "agent_created", "started", "invoked", "delivery", "action", "sent", "closed",
    "agent_failed", "quiescence", "late_return", "retry", "finished", "stopped",
})


def _text(value: JsonValue) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


def _investigation(tx, case_id, event):
    """Join the recorded call to its own outcome without changing the Case journal."""
    _, reply, _ = tx.turn(case_id, event["turn"])
    call = reply["tool_calls"][event["ordinal"]]
    args = call["function"]["arguments"]
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    fields = {k: args[k] for k in ("purpose", "device", "command") if k in args}
    return dict(
        tool=event["name"], call_id=call["id"], **fields,
        result=event.get("feedback") or event.get("result") or event.get("reason_code"),
    )


def _steps(events: Iterable[dict[str, JsonValue]]) -> Iterable[dict[str, JsonValue]]:
    identities = {}
    for index, event in enumerate(events, 1):
        actor = event.get("actor")
        if event["kind"] in {"started", "agent_created"} and "role" in event:
            identities[actor] = (event["role"], event["task_id"])
        role, task = identities.get(actor, ("host", None))
        kind = event["kind"]
        if kind not in EVENT_KINDS:
            continue
        detail = " · ".join(filter(None, (_text(event.get(key)) for key in (
            "turn", "name", "outcome", "reason_code", "message_id", "request_id",
        ))))
        yield {
            "stage": "execution", "source_sequence": index, "kind": kind,
            "role": role, "agent_id": actor, "task_id": task, "detail": detail,
            "recorded_at": _text(event.get("recorded_at")),
        }


def export_agent_trajectory(
    directory: Path, case_id: str, diagnosis_events: Iterable[dict[str, JsonValue]], *, db_path: Path,
) -> Path:
    events = tuple(diagnosis_events)
    steps = list(_steps(events))
    reads = [s for s in steps if s["kind"] == "action"
             and events[s["source_sequence"] - 1].get("name") in ("bash", "read_cli")]
    if reads:
        from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

        with SQLiteDomainStore(db_path, read_only=True).transaction(write=False) as tx:
            for step in reads:
                event = events[step["source_sequence"] - 1]
                step["investigation"] = _investigation(tx, case_id, event)
    for sequence, step in enumerate(steps, 1):
        step["sequence"] = sequence
    directory.mkdir(parents=True, exist_ok=True)
    path = export_target(directory, f"{TRACE_STEM}.json", db_path)
    write_atomic(path, serialize({
        "case_id": case_id,
        "ordering": "recorded_execution_order", "events": steps,
    }))
    return path
