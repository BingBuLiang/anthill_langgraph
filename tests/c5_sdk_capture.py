"""Opt-in capture of mock SDK requests. Enable with -p c5_sdk_capture and --c5-capture."""

from collections import defaultdict
from contextlib import closing
from json import dumps, loads
from pathlib import Path
from sqlite3 import connect

import httpx
import pytest

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.diagnosis.agents.structured import verification_model_call
from anthill.network.raw_outputs import RawOutputStore


def pytest_addoption(parser):
    parser.addoption("--c5-capture", type=Path, help="Write offline SDK measurements as JSON")


@pytest.fixture(autouse=True)
def capture_native_wire(request, monkeypatch, tmp_path):
    output = request.config.getoption("--c5-capture")
    if output is None:
        yield
        return

    calls = []
    archive = []
    dispatch = httpx.MockTransport.handle_async_request
    read_archive = RawOutputStore._verified

    def capture_archive(store, digest, size, account=None):
        data = read_archive(store, digest, size, account)
        archive.append({"bytes": len(data), "budgeted": account is not None})
        return data

    async def capture(transport, http_request):
        if http_request.url.path.endswith("/chat/completions"):
            call = verification_model_call.get()
            row = {
                "wire_bytes": len(http_request.content),
                "assignment": call.assignment_ref if call else None,
                "request": loads(http_request.content),
            }
            calls.append(row)
            response = await dispatch(transport, http_request)
            if response.is_success:
                row["actions"] = [
                    tool["function"]["name"] for choice in response.json().get("choices", ())
                    for tool in choice.get("message", {}).get("tool_calls", ())
                ]
            return response
        return await dispatch(transport, http_request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", capture)
    monkeypatch.setattr(RawOutputStore, "_verified", capture_archive)
    yield
    if not calls:
        return
    events = []
    for path in sorted(tmp_path.rglob("*.db")):
        with closing(connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for (payload,) in db.execute("select payload from diagnosis_events order by sequence"):
                events.append(loads(payload))
    captured = loads(output.read_text()) if output.exists() else {}
    captured[request.node.nodeid] = {"calls": calls, "events": events, "archive": archive}
    output.write_text(dumps(captured, ensure_ascii=False, indent=2))


def measure(calls):
    """Count compact JSON leaf partitions plus the remainder of the original request body."""
    def size(value):
        return len(dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    raw_coverage = defaultdict(set)
    result = []
    for call in calls:
        wire = call["request"]
        schemas = wire.get("tools", ())
        messages = wire["messages"]
        raw_instruction_bytes = sum(len(row["content"].encode()) for row in messages
                                    if row["role"] == "system")
        tool_feedback_bytes = sum(len(row["content"].encode()) for row in messages
                                  if row["role"] == "tool")
        payload = loads(messages[-1]["content"])
        context = payload.get("context_pack", payload.get("context", {}))
        decision = payload.get("context_pack", {})
        progress = payload.get("progress", {})
        graph = context.get("cognition_graph") or {}
        windows = material_ranges(payload)
        counts = {
            "system": raw_instruction_bytes,
            "schema": size(schemas) if schemas else 0,
            "tools": {row["function"]["name"]: size(row) for row in schemas},
            "task_scope": size({k: context[k] for k in (
                "diagnosis_goal", "scoping_result", "investigation_scope", "task_constraints",
            ) if k in context}) + size({k: payload[k] for k in (
                "reported_symptoms", "case_prompt", "allowed_operations",
            ) if k in payload}),
            "evidence": size({k: context[k] for k in (
                "evidence_summary", "evidence_lineage", "retained_spans",
                "evidence_summary_format",
            ) if k in context}),
            "evidence_items": sum(len(row["evidence"])
                                  if row.get("group_type") == "shared_config_evidence" else 1
                                  for row in context.get("evidence_summary", ())),
            "working_set": size(context["materials"]) if context.get("materials") else 0,
            "windows": len(windows),
            "topology": size(context.get("topology", {})),
            "topology_nodes": len((context.get("topology") or {}).get("nodes", ())),
            "topology_relations": len((context.get("topology") or {}).get("edges", ())),
            "graph": size(graph),
            "nodes": len(graph.get("nodes", ())),
            "relations": len(graph.get("relations", ())),
            "reports_assignment": size({
                "feedback": payload.get("feedback"), "reports": decision.get("verification_reports"),
                "goal": payload.get("goal"), "exact_targets": payload.get("exact_targets"),
                "prior_reports": context.get("prior_verification_reports"),
            }),
            "skills": size({k: context[k] for k in (
                "skill_catalog", "knowledge_slices", "skill_feedback",
            ) if k in context}),
            "feedback": tool_feedback_bytes + size({k: payload[k] for k in (
                "admission_feedback", "admission_correction", "admission_correction_history",
                "schema_feedback", "tool_feedback",
            ) if k in payload}) + size({k: context[k] for k in (
                "evidence_access_feedback", "read_feedback",
            ) if k in context}) + size({k: progress[k] for k in (
                "reference_issues", "read_statuses",
            ) if k in progress}),
            "correction": size({k: payload[k] for k in (
                "admission_feedback", "admission_correction", "admission_correction_history",
                "schema_feedback",
            ) if payload.get(k)}),
        }
        counts["other_wire"] = call["wire_bytes"] - sum(counts[k] for k in (
            "system", "schema", "task_scope", "evidence", "working_set", "topology", "graph",
            "reports_assignment", "skills", "feedback",
        ))
        raw = repeated = unique = unknown = 0
        for window in windows:
            length = len(window["text"].encode())
            raw += length
            if window.get("text_lossy") or window["end_byte"] - window["start_byte"] != length:
                unknown += length
                continue
            key = (call["assignment"] or messages[0]["content"].splitlines()[0],
                   window["ref"], window["stream"], window["text"])
            covered = raw_coverage[key]
            current = set(range(window["start_byte"], window["end_byte"]))
            repeated += len(covered & current)
            unique += len(current - covered)
            covered.update(current)
        result.append({
            **counts, "wire_bytes": call["wire_bytes"], "raw": raw, "repeated": repeated,
            "unique": unique, "unknown_coordinates": unknown, "payload": size(payload),
            "role": messages[0]["content"].splitlines()[0], "actions": call.get("actions", []),
            "phase": payload.get("execution_phase"),
        })
    return result
