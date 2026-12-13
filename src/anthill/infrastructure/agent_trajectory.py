"""Render committed Runtime execution order as SVG and JSON."""

from collections.abc import Iterable
from pathlib import Path
from xml.sax.saxutils import escape

from pydantic import JsonValue

from anthill.infrastructure.export_files import serialize, write_atomic

TRACE_STEM = "multi_agent_trace"
EVENT_KINDS = frozenset({
    "initialized", "started", "invoked", "delivery", "action", "sent", "closed",
    "agent_failed", "quiescence", "late_return", "retry", "independent_evaluation", "finished", "stopped",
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
        color = "#215990"
        heading = f'{step["stage"]} / {step["role"]} / {step["kind"]}'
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
) -> Path:
    steps = list(_steps(diagnosis_events))
    for sequence, step in enumerate(steps, 1):
        step["sequence"] = sequence
    graph_path = directory / f"{TRACE_STEM}.svg"
    write_atomic(directory / f"{TRACE_STEM}.json", serialize({
        "case_id": case_id,
        "ordering": "recorded_execution_order", "events": steps,
    }))
    write_atomic(graph_path, _svg(steps, case_id))
    return graph_path
