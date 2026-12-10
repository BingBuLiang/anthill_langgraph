"""Verify the recorded Q37 GDA interaction facts in the P2 private format (offline)."""

import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from anthill.infrastructure.agent_backends.model_debug import (
    LocalGroupedInteractionArchive,
    read_grouped_interaction_frame,
)


def trace_locators(event: dict) -> dict:
    data = dict(event["payload"])
    if event["kind"] == "evidence_access" and "windows" in data:
        entries = data.pop("windows")
        assert all(isinstance(window, dict) and "text" not in window for window in entries)
        data["window_receipt_locators"] = entries
    return {**event, "payload": data}


def audit(root: Path) -> dict:
    exported = root / f"{root.name}.json"
    sources: dict[Path, str] = {}

    def read(path: Path) -> dict:
        data = path.read_bytes()
        sources[path] = sha256(data).hexdigest()
        return json.loads(data)

    run = read(exported)
    events = run["diagnosis_trace"]
    dispatches = [e["payload"] for e in events if e["kind"] == "diagnosis_action_space_dispatched"]
    responses = [
        read(path)["body"]["choices"][0]["message"]
        for path in sorted((root / "sdk").glob("*-response.json"))
    ][-len(dispatches) :]
    assert len(responses) == len(dispatches) == 20
    (actor,) = {
        e["payload"]["actor"]
        for e in events
        if e["kind"] == "evidence_access"
        and e["payload"].get("invocation", "").startswith("diagnosis:")
    }
    requests = [read(path)["body"] for path in sorted((root / "sdk").glob("*-request.json"))][
        -len(dispatches) :
    ]
    workbenches = [
        json.loads(
            next(msg["content"] for msg in reversed(request["messages"]) if msg["role"] == "user")
        )
        for request in requests
    ]
    route_windows = [
        [
            window
            for window in view.get("evidence_working_set", ())
            if window.get("device") == "CORE_SW_02"
            and window.get("command") == "display ip routing-table"
        ]
        for view in workbenches[1:4]
    ]
    # No inference about the default route is made from a folded prefix.
    assert len({window["observation_id"] for group in route_windows for window in group}) == 1
    assert len({window["blob_digest"] for group in route_windows for window in group}) == 1
    route_coverage = [
        sorted([window["start_byte"], window["end_byte"]] for window in group)
        for group in route_windows
    ]
    assert route_coverage == [
        [[0, 4096], [4096, 6632]],
        [[4096, 6632]],
        [[0, 4096], [4096, 6632]],
    ]
    projections = {}
    for view in workbenches:
        for exchange in view.get("recent_interactions", ()):
            if exchange.get("current_feedback"):
                for item in exchange["actions"]:
                    key = item["call_id"]
                    assert key not in projections
                    projections[key] = item["result"]
    read_keys = {"evidence_access", "native_tool_arguments", "native_tool_batch"}
    observation_results = {
        e["payload"]["observation_id"]: {"kind": e["kind"], "payload": e["payload"]}
        for e in events
        if e["kind"] == "diagnosis_read" and e["payload"].get("observation_id")
    }
    ordered: dict[tuple[str, str], list[dict]] = {}
    corrections = {}
    for event in events:
        data = event["payload"]
        if event["kind"] == "diagnosis_correction":
            corrections[data["diagnosis_revision"]] = {
                "kind": event["kind"],
                "payload": data,
            }
        elif event["kind"] in read_keys:
            inv = data.get("invocation", "")
            if not inv.startswith("diagnosis:"):
                continue
            if event["kind"] == "native_tool_batch":
                rows = data.get("results", ()) or data.get("skipped", ())
            else:
                rows = [data]
            for row in rows:
                call_id = row.get("tool_call_id", row.get("call_id"))
                if call_id:
                    ordered.setdefault((inv, call_id), []).append(
                        {"kind": event["kind"], "payload": row}
                    )

    counts: Counter[str] = Counter()
    with TemporaryDirectory(prefix="q37-p2-archive-") as directory:
        target = Path(directory)
        role = "diagnosis.general"
        archive = LocalGroupedInteractionArchive(target, run["case_id"], actor, None, role=role)
        expected = []
        for round_index, (assistant, dispatch) in enumerate(
            zip(responses, dispatches, strict=True)
        ):
            invocation = dispatch["invocation"]
            assert invocation == f"diagnosis:{round_index}"
            binding = {"invocation": invocation}
            ref = archive.append("assistant_received", binding, assistant)
            assert ref["status"] == "SAVED", (invocation, ref["status"])
            expected.append((ref, "assistant_received", binding, assistant))
            for position, call in enumerate(assistant["tool_calls"]):
                call_id, name = call["id"], call["function"]["name"]
                history = ordered[(invocation, call_id)]
                projection = projections.get(call_id)
                if projection is None:
                    # The final respond was rejected before another SDK request.
                    # Archive that actual Trace record; do not invent a sent result.
                    assert invocation == "diagnosis:19" and name == "respond"
                    correction = corrections[round_index]
                    assert correction["payload"]["detail"][0]["field_path"] == "summary"
                    body = json.dumps(
                        correction["payload"], separators=(",", ":"), ensure_ascii=False
                    )
                    history = [*history, correction]
                    counts["trace_only"] += 1
                else:
                    assert projection.get("call_id", call_id) == call_id
                    if observation := observation_results.get(projection.get("observation_id")):
                        history = [*history, observation]
                    body = json.dumps(projection, separators=(",", ":"), ensure_ascii=False)
                    counts["wire_result"] += 1
                # Trace "windows" contains receipt/coverage metadata, not raw
                # text. Preserve those values under the explicit locator key.
                history = [trace_locators(event) for event in history]
                tool_result = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": body,
                    "detached_feedback": {"historical_events": history},
                }
                binding = {
                    "invocation": invocation,
                    "tool_call_id": call_id,
                    "submission_index": position,
                }
                ref = archive.append("tool_outcome", binding, tool_result)
                assert ref["status"] == "SAVED", (invocation, position, ref["status"])
                expected.append((ref, "tool_outcome", binding, tool_result))

        # Verify every previously returned frame again after all later appends.
        for ref, kind, bindings, payload in expected:
            row = read_grouped_interaction_frame(
                target, run["case_id"], actor, role=role, record_ref=ref
            )
            assert row["kind"] == kind and row["payload"] == payload
            verified_binding = row["binding"]
            assert isinstance(verified_binding, dict)
            assert all(verified_binding[key] == value for key, value in bindings.items())
        group_sizes = [path.stat().st_size for path in target.rglob("*.jsonl")]
        assert len(expected) == 56 and len(group_sizes) == 20
        assert archive.room()[0] == 12 and counts == {"wire_result": 35, "trace_only": 1}

    assert all(sha256(path.read_bytes()).hexdigest() == digest for path, digest in sources.items())
    return {
        "assistant_responses": 20,
        "tool_outcomes": 36,
        "q37_g2_g4_exact_wire_route_coverage": route_coverage,
        "independent_frames": 56,
        "logical_groups": len(group_sizes),
        "largest_group_bytes": max(group_sizes),
        "total_group_bytes": sum(group_sizes),
        "result_sources": counts,
        "original_files_unchanged": len(sources),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archived_run", type=Path)
    print(json.dumps(audit(parser.parse_args().archived_run.resolve()), sort_keys=True))
