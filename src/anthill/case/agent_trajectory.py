"""Render the recorded diagnosis and repair execution order as SVG and JSON."""

from collections.abc import Iterable
from pathlib import Path
from xml.sax.saxutils import escape

from pydantic import JsonValue

from anthill.case.diagnosis_graph_export import serialize, write_atomic
from anthill.case.diagnosis_trace import derive_trace_action_tag

TRACE_STEM = "multi_agent_trace"

# Internal context projections can outnumber the tool and decision events.
EVENT_KINDS = frozenset({
    "diagnosis_started", "scoping_started", "scoping_turn", "scoping_result",
    "llm_started", "llm_finished", "llm_retry", "verification_report",
    "scoping_read_admitted", "scoping_read", "diagnosis_read", "verification_read",
    "diagnosis_correction", "diagnosis_turn", "diagnosis_turn_rejected",
    "diagnosis_stopped", "diagnosis_failed",
    "agent_call", "agent_error", "network_read", "evidence_lookup", "proposal_rejected",
    "candidate", "analysis", "revision_requested", "stopped",
})


def _text(value: JsonValue) -> str:
    if not isinstance(value, str):
        return ""
    printable = "".join(char if char.isprintable() else " " for char in value)
    return " ".join(printable.split())


def _steps(
    stage: str, events: Iterable[dict[str, JsonValue]], *, show_action_tags: bool,
) -> Iterable[dict[str, JsonValue]]:
    calls: dict[str, str] = {}
    for source_sequence, event in enumerate(events, 1):
        kind = _text(event.get("kind"))
        if kind not in EVENT_KINDS:
            continue
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        role = _text(payload.get("role")) or _text(payload.get("actor"))
        call = _text(payload.get("call_id"))
        if kind == "llm_started" and call and role:
            calls[call] = role
        if not role and call:
            role = calls.get(call, "")
        if not role:
            role = {
                "candidate": "repair.synthesis", "analysis": "repair.analysis",
            }.get(kind, "host")
        action = payload.get("action")
        request = payload.get("request")
        command = ""
        if isinstance(request, dict):
            args = request.get("args")
            command = (
                _text(request.get("command"))
                or (_text(args.get("command")) if isinstance(args, dict) else "")
                or _text(request.get("operation"))
            )
            command = " ".join(filter(None, (_text(request.get("device")), command)))
        detail = " · ".join(dict.fromkeys(filter(None, (
            call, _text(action.get("kind") if isinstance(action, dict) else action),
            command, _text(payload.get("assessment") or payload.get("decision")),
            _text(payload.get("status") or payload.get("outcome")),
            _text(payload.get("code") or payload.get("stop_code") or payload.get("error_code")),
            _text(payload.get("reason") or payload.get("feedback") or payload.get("summary")),
        ))))
        action_tag = ""
        if show_action_tags:
            action_tag = _text(event.get("action_tag"))
            if not action_tag and stage == "diagnosis":
                action_tag = derive_trace_action_tag(kind, payload) or ""
        yield {
            **({"action_tag": action_tag} if action_tag else {}),
            "stage": stage, "source_sequence": source_sequence, "kind": kind, "role": role,
            "recorded_at": _text(event.get("recorded_at")), "detail": detail[:800],
            "candidate_revision": event.get("candidate_revision"),
        }


def _svg(steps: list[dict[str, JsonValue]], case_id: str) -> str:
    width, row_height = 1180, 42
    height = 122 + row_height * max(len(steps), 1)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}" role="img">',
             '<title>Agent execution trajectory</title>',
             '<rect width="100%" height="100%" fill="#f4f7fa"/>',
             '<g font-family="system-ui, sans-serif" fill="#1a2938">',
             '<text x="28" y="33" font-size="23" font-weight="700">'
             'Agent execution trajectory</text>',
             f'<text x="28" y="55" font-size="13">{escape(_text(case_id))}</text>',
             '<text x="28" y="76" font-size="12" fill="#48596b">Recorded order · '
             'Selected tool, model, and decision events</text>']
    if not steps:
        parts.append('<text x="28" y="120" font-size="14">No matching events recorded.</text>')
    else:
        last_y = 109 + row_height * (len(steps) - 1)
        parts.append(f'<path d="M43 109 V{last_y}" stroke="#a2afbd" stroke-dasharray="3 4"/>')
    for step in steps:
        sequence = int(str(step["sequence"]))
        y = 109 + row_height * (sequence - 1)
        color = "#17644f" if step["stage"] == "repair" else "#215990"
        heading = f'{step["stage"]} / {step["role"]} / {step["kind"]}'
        if revision := step.get("candidate_revision"):
            heading += f" / v{revision}"
        if tag := step.get("action_tag"):
            heading += f" · {tag}"
        detail = str(step["detail"])
        fitted = detail if len(detail) <= 130 else detail[:127] + "..."
        tooltip = f'{heading}\n{step["recorded_at"]}\n{detail}'
        parts.extend((
            f'<g><title>{escape(tooltip)}</title>',
            f'<circle cx="43" cy="{y}" r="13" fill="{color}"/>',
            f'<text x="43" y="{y + 4}" fill="#fff" text-anchor="middle" '
            f'font-size="10">{sequence}</text>',
            f'<rect x="65" y="{y - 15}" width="1085" height="36" rx="5" fill="#fff"/>',
            f'<text x="75" y="{y - 1}" font-size="13" font-weight="650" '
            f'fill="{color}">{escape(heading)}</text>',
            f'<text x="75" y="{y + 14}" font-size="12">{escape(fitted)}</text></g>',
        ))
    return "\n".join((*parts, "</g>", "</svg>", ""))


def export_agent_trajectory(
    directory: Path, case_id: str, diagnosis_events: Iterable[dict[str, JsonValue]],
    repair_events: Iterable[dict[str, JsonValue]] = (), *, repair_run_id: JsonValue = None,
    show_action_tags: bool = False,
) -> Path:
    steps = list(_steps("diagnosis", diagnosis_events, show_action_tags=show_action_tags))
    steps.extend(_steps("repair", repair_events, show_action_tags=show_action_tags))
    for sequence, step in enumerate(steps, 1):
        step["sequence"] = sequence
    graph_path = directory / f"{TRACE_STEM}.svg"
    write_atomic(directory / f"{TRACE_STEM}.json", serialize({
        "case_id": case_id, "repair_run_id": repair_run_id,
        "ordering": "recorded_execution_order", "events": steps,
    }))
    write_atomic(graph_path, _svg(steps, case_id))
    return graph_path
