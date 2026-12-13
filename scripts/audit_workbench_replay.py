"""Inspect archived Q37 SDK metadata without replaying the old protocol."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from pydantic_core import to_json
from anthill.ctbench.sdk_audit import _raw_bytes

def objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def measure(path):
    data = json.loads(path.read_bytes())
    body = data.get("body", data)
    messages = body["messages"]
    parts = [
        (m["role"], json.loads(m["content"])) for m in messages if m["role"] in ("user", "tool")
    ]
    current = parts[-1][1]
    system = messages[0]["content"]
    historical_role = next((name for header, name in (
        ("# Scoping Agent", "scoping"), ("# General Diagnosis Agent", "gda"),
        ("# Hypothesis Verification Agent", "hva"),
    ) if system.startswith(header)), "initialization")
    view = current.get("context_pack", current.get("context", {}))
    fields = {
        k: len(to_json(v)) for k, v in current.items() if k not in ("context_pack", "context")
    }
    fields.update({"view." + k: len(to_json(v)) for k, v in view.items()})
    rows = [o for _, part in parts for o in objects(part)]
    keys = Counter(k for row in rows for k in row)
    intervals = defaultdict(list)
    core = []
    reports = []
    handoffs = []
    for role, part in parts:
        for row in objects(part):
            if "report_ref" in row and "rationale" in row:
                reports.append((role, row["report_ref"], row.get("target_version")))
            if row.get("primitive") == "HANDOFF" and "payload" in row:
                handoffs.append(row["message_id"])
            if row.get("observation_id") and {"text", "start_byte", "end_byte"} <= row.keys():
                add(intervals, core, row["observation_id"], row, row.get("stream", "stdout"), row)
            if str(row.get("ref", "")).startswith("obs:"):
                for stream, spec in row.get("streams", {"stdout": row}).items():
                    for span in spec.get("ranges", ()):
                        if "text" in span:
                            add(intervals, core, row["ref"], row, stream, span)
    duplicate = 0
    for spans in intervals.values():
        end = 0
        for a, b in sorted(spans):
            duplicate += max(0, min(b, end) - a)
            end = max(end, b)
    old = [
        {row["observation_id"] for row in rows if "observation_id" in row}
        for rows in (
            view.get("observation_summary", ()),
            view.get("evidence_catalog", ()),
            current.get("evidence_working_set", ()),
        )
    ]
    material_ids = [row["ref"] for row in view.get("materials", ())]
    commands = current.get("executable_read_targets", {}).get("READ_CLI", ())
    calls = [
        call
        for message in messages
        if message["role"] == "assistant"
        for call in message.get("tool_calls") or ()
    ]
    return dict(
        native_tools=[call["function"]["name"] for call in calls],
        paired_results=sum(role == "tool" for role, _ in parts),
        command_devices=len({item["device"] for item in commands}),
        command_pairs=len(commands),
        observations=len(set.union(*old, set(material_ids))),
        triplicated_observations=len(set.intersection(*old)),
        duplicate_materials=len(material_ids) - len(set(material_ids)),
        admission=(current.get("admission_feedback") or {}).get("code"),
        role=historical_role,
        workbench=len(to_json(current)),
        last_user=len(messages[-1]["content"].encode()),
        sdk=len(to_json(body)),
        fields=fields,
        raw=_raw_bytes([part for _, part in parts]),
        overlap=duplicate,
        core_route=sorted(core),
        legacy_views=sum(
            keys[k] for k in ("observation_summary", "evidence_working_set", "evidence_catalog")
        ),
        management=sum(
            keys[k]
            for k in (
                "receipt_id",
                "blob_digest",
                "slice_digest",
                "digest",
                "next_delivery",
                "pending_delivery",
            )
        ),
        command_lists=keys["executable_read_targets"],
        reports=[r[0] for r in reports],
        extra_reports=len(reports) - len({(ref, str(version)) for _, ref, version in reports}),
        handoffs=len(handoffs),
        extra_handoffs=len(handoffs) - len(set(handoffs)),
    )


def add(intervals, core, ref, item, stream, span):
    interval = (span["start_byte"], span["end_byte"])
    intervals[ref, stream].append(interval)
    if item.get("device") == "CORE_SW_01" and item.get("command") == "display ip routing-table":
        core.append(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archived_requests", metavar="request.json", type=Path, nargs="+")
    args = parser.parse_args()
    print(json.dumps([measure(path) for path in args.archived_requests], indent=2))


if __name__ == "__main__":
    main()
