"""Final, request-local presentation of Host-checked knowledge and interactions."""

from copy import deepcopy
from json import loads

from pydantic_core import to_json


def _pick(row, *keys):
    return {key: row[key] for key in keys if key in row and row[key] is not None}


def _materials(current, view):
    entries = {}

    def entry(row):
        ref = row["observation_id"]
        item = entries.setdefault(ref, {"ref": ref})
        item.update(_pick(row, "device", "command", "collected_at", "capture_scope"))
        if row.get("operation") != "READ_CLI":
            item.update(_pick(row, "operation"))
        if row.get("status") != "SUCCEEDED":
            item.update(_pick(row, "status", "error", "error_code"))
        if row.get("epoch_match") != "MATCH":
            item.update(_pick(row, "epoch_match"))
        if row.get("active") is False:
            item["active"] = False
        return item

    def stream(item, row):
        name = row.get("stream", "stdout")
        data = item.setdefault("streams", {}).setdefault(name, {})
        data.update(_pick(row, "captured_bytes", "capture_complete", "truncated"))
        return data

    for row in view.pop("observation_summary", ()):
        item = entry(row)
        if row.get("raw_archive_status") != "AVAILABLE":
            item.update(_pick(row, "raw_archive_status", "raw_archive_error"))
        for source in row.get("raw_output_refs", ()):
            if (
                source.get("stream") == "stderr"
                and source.get("captured_bytes") == 0
                and source.get("capture_complete")
                and not source.get("truncated")
            ):
                continue
            stream(item, source)
        item.update(_pick(row, "evidence_id", "fact_locators"))
    for row in current.pop("evidence_working_set", ()):
        data = stream(entry(row), row)
        part = _pick(row, "start_byte", "end_byte", "start_line", "text", "evidence_ref")
        if row.get("text_lossy"):
            part["text_lossy"] = True
        if row.get("source_ref"):
            part["source_ref"] = row["source_ref"]
        data.setdefault("ranges", []).append(part)
    options = view.get("evidence_access_options") or {}
    for row in options.pop("delivered_windows", ()):
        data = stream(entry(row), row)
        if not any(
            r.get("evidence_ref") == row.get("evidence_ref")
            and (r["start_byte"], r["end_byte"]) == (row["start_byte"], row["end_byte"])
            for r in data.get("ranges", ())
        ):
            data.setdefault("previous_ranges", []).append(
                _pick(row, "start_byte", "end_byte", "evidence_ref")
            )
    for item in entries.values():
        streams = item.get("streams", {})
        for data in streams.values():
            ranges = data.get("ranges")
            if not ranges:
                data["availability"] = "EMPTY" if data.get("captured_bytes") == 0 else "RETRIEVABLE"
                continue
            ranges.sort(key=lambda part: part["start_byte"])
            end = 0
            complete = data.get("capture_complete") and not data.get("truncated")
            for part in ranges:
                complete = complete and end == part["start_byte"] and not part.get("text_lossy")
                end = part["end_byte"]
            data["coverage"] = (
                "FULL" if complete and end == data.get("captured_bytes") else "PARTIAL"
            )
        if set(streams) == {"stdout"}:
            item.update(item.pop("streams")["stdout"])
    if entries:
        view["materials"] = list(entries.values())


_PRIVATE = {
    "blob_digest",
    "slice_digest",
    "digest",
    "content_sha256",
    "receipt_id",
    "receipt_refs",
    "projected_receipt_refs",
    "next_delivery",
    "not_yet_confirmed_ranges",
    "new_confirmed_coverage_bytes",
    "previously_delivered_ranges",
    "max_window_bytes",
    "task_revision",
    "projection_source",
    "pending_delivery",
    "unconfirmed_ranges",
}


def _present(value, seen):
    if isinstance(value, list):
        return [_present(row, seen) for row in value]
    if not isinstance(value, dict):
        return value
    if {"request_id", "case_id", "operation", "device"} <= value.keys():
        value = {k: v for k, v in value.items() if k not in {"request_id", "case_id", "task_ref"}}
    if value.get("report_ref") and value.get("indexed"):
        locator = _pick(
            value, "report_ref", "target_ref", "target_version", "coverage", "status", "applicable"
        )
        locator["availability"] = "RETRIEVABLE"
        if value.get("delivery_status") == "UNCONFIRMED":
            locator["citation"] = "RECALL_REQUIRED"
        return locator
    if value.get("report_ref") and "rationale" in value:
        key = ("REPORT", value["report_ref"], value.get("target_version"))
        if key in seen:
            return _pick(
                value,
                "report_ref",
                "target_version",
                "status",
                "execution_outcome",
                "stop_reason",
                "applicable",
            )
        seen.add(key)
    if (
        value.get("primitive") in ("HANDOFF", "REPORT")
        and "payload" in value
        and value.get("message_id")
    ):
        key = (value["primitive"], value["message_id"])
        if key in seen:
            return _pick(value, "primitive", "message_id")
        seen.add(key)
        value = _pick(value, "primitive", "message_id", "correlation_ref", "payload")
    if value.get("relation_type") == "ROUTE_NEXT_HOP":
        value = value.copy()
        target = value.get("reported_target") or value.get("target_object") or {}
        if "prefix" in target and "observer" in target:
            value.pop("reported_target" if value.get("reported_target") else "target_object")
            for key, item in target.items():
                field = {
                    "observer": "source",
                    "prefix": "destination_prefix",
                    "interface": "egress",
                    "out_interface": "egress",
                }.get(key, key)
                if field in value:
                    value.setdefault("route", {})[field] = item
                else:
                    value[field] = item
    return {
        key: item
        if key in {"fact", "attributes", "arguments", "parameters"}
        else _present(item, seen)
        for key, item in value.items()
        if key not in _PRIVATE
    }


def project_request(messages: list[dict], current: dict) -> list[dict]:
    """Prefer current knowledge over repeated feedback, then the latest real exchange."""
    projected = list(messages)
    current = deepcopy(current)
    view = current.get("context_pack", current.get("context", {}))
    _materials(current, view)
    if view.get("initial_handoff") and view.get("scoping_result"):
        view["scoping_result"] = _pick(
            view["scoping_result"],
            "outcome",
            "stop_reason",
            "return_trigger",
            "limitations",
            "scoping_raw_coverage",
            "topology_refs",
            "observation_refs",
            "evidence_refs",
        )
    if current.get("exact_targets"):
        targets = current["exact_targets"]
        devices = (view.get("investigation_scope") or {}).get("observation_targets", ())
        if all(set(row) == {"device"} for row in targets) and {
            row["device"] for row in targets
        } == set(devices):
            view["investigation_scope"].pop("observation_targets", None)
    seen = set()
    # Process the Workbench first even when feedback precedes it in JSON order.
    for key in ("context_pack", "context"):
        if key in current:
            current = {key: current.pop(key), **current}
            break
    projected[-1] = {**messages[-1], "content": to_json(_present(current, seen)).decode()}
    for index in reversed(range(len(messages) - 1)):
        message = messages[index]
        if message.get("role") == "tool":
            result = loads(message["content"])
            public = _present(result, seen)
            if result != public:
                projected[index] = {**message, "content": to_json(public).decode()}
    return projected


def material_ranges(payload: dict) -> list[dict]:
    """Enumerate resident bytes with their observation and stream coordinates."""
    view = payload.get("context_pack", payload.get("context", payload))
    return [
        {
            **_pick(item, "ref", "device", "operation", "command", "epoch_match"),
            **_pick(data, "captured_bytes", "capture_complete", "truncated"),
            "stream": name,
            **part,
        }
        for item in view.get("materials", ())
        for name, data in item.get("streams", {"stdout": item}).items()
        for part in data.get("ranges", ())
    ]
