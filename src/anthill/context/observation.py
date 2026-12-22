"""Authorized observation and span locators. Metadata is not a delivery receipt."""


from datetime import UTC, datetime

from anthill.case.records import current_epochs
from anthill.context.feedback import STALL_ROUNDS
from anthill.evidence.coverage import range_gaps
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.sources import verified_restore
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, ObservationRecord
from anthill.evidence.pool import EvidenceSpan
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.windows import delivered_before, first_window
from anthill.host.history import raw_span_visible
from anthill.host.policy import authorized_stdout

Source = tuple[ObservationRecord, EvidenceSpan]


def evidence_metadata(case_id: str, pin: str, source: Source) -> dict | None:
    observation, span = source
    if (observation.case_id != case_id or span.span_id != pin
            or span.observation_id != observation.observation_id):
        return None
    return {
        "version_ref": pin, "observation_id": span.observation_id,
        "stream": span.stream, "byte_range": [span.start_byte, span.end_byte],
        "operation": observation.operation, "device": observation.device,
        "command": span.command, "origin": span.origin.value,
        "coverage": span.coverage.completeness.value, "coverage_domain": span.coverage.domain,
        "negative_proof": span.coverage.negative_proof.value,
        "capture_complete": span.capture_complete,
        "truncated": observation.truncated or span.truncated,
        "collected_at": observation.collected_at.isoformat(),
        "version": span.version.model_dump(mode="json", exclude_none=True),
    }


def recoverable_observations(case, epochs, observations, candidates):
    if not candidates:
        return set()
    now = datetime.now(UTC)
    return {row.observation_id for row in observations
            if row.observation_id in candidates and authorized_stdout(case, row)
            and row.matches_epochs(epochs) and observation_fresh(row, now)}


def observation_index(observations, *, actor: str, verification: bool, inherited=()) -> list[dict]:
    """Temporary discovery list. Verification defaults to the actor's own observations."""
    return [
        {
            "observation_id": row.observation_id, "device": row.device,
            "operation": row.operation, "status": row.status.value,
            **({"command": row.request.command} if row.request else {}),
            "collected_at": row.collected_at.isoformat(),
            **({"raw_archive_status": row.raw_archive_status} if row.raw_archive_status else {}),
            "truncated": row.truncated,
            **({"cli_status": row.payload["cli_status"]} if row.payload.get("cli_status") else {}),
        }
        for row in observations if not verification or row.initiator == actor or row.observation_id in inherited
    ]


def visible_observations(summary, resident):
    """Current stdout bytes [start, end). Omission means no confirmed visible range."""
    # The presentation already separates historical versions from live, immutable captures.
    spans = {}
    for oid, stream, start, end, pin in resident:
        if stream == "stdout" and start < end:
            spans.setdefault(oid, []).append((start, end, pin))

    rows = []
    for item in summary:
        row = {key: item[key] for key in ("observation_id", "device", "command", "source_in")
               if key in item}
        # Only a confirmed complete, recoverable CLI result can omit all status fields.
        if not (item.get("status") == "SUCCEEDED" and item.get("raw_archive_status") == "AVAILABLE"
                and item.get("truncated") is False and item.get("cli_status") == "OUTPUT_PRESENT"):
            for key in ("status", "raw_archive_status", "truncated", "cli_status"):
                if key in item:
                    row[key] = item[key]
        windows = spans.get(row["observation_id"])
        if not windows:
            rows.append(row)
            continue
        start = min(a for a, _, _ in windows)
        end = max(b for _, b, _ in windows)
        ranges = []
        for left, right in range_gaps((start, end), windows):
            ranges.append([start, left])
            start = right
        ranges.append([start, end])
        rows.append({**row, "visible_ranges": ranges})
    return rows


def deliver_stdout(
    tx,
    case_id,
    actor,
    observation: ObservationRecord,
    result: dict,
    *,
    allow_model_raw_output,
    store,
    epochs,
    material,
) -> dict:
    """Publish an authorized first stdout window without creating an evidence span."""
    if cli_status := observation.payload.get("cli_status"):
        result = {**result, "cli_status": cli_status}
    if not allow_model_raw_output or store is None:
        return result
    result = {key: value for key, value in result.items() if key != "archived_stdout"}
    case = tx.get(case_id)
    oid = observation.observation_id
    raw = next((item for item in observation.raw_output_refs if item.stream == "stdout"), None)

    if (
        not authorized_stdout(case, observation)
        or not observation.matches_epochs(epochs)
        or not observation.matches_epochs(current_epochs(tx, case_id))
        or raw is None
    ):
        return {**result, "raw_delivery": "ARCHIVE_SOURCE_UNAVAILABLE"}
    if raw.truncated or raw.capture_complete is False:
        result = {**result, "_capture_incomplete": True}
    end = min(raw.captured_bytes, MAX_WINDOW_BYTES)
    history = tx.history(case_id, actor)

    def repeated_visible(pin):
        # An unrelated stall or an earlier delivery cannot establish current visibility.
        turn = tx.instances(case_id)[actor]["turn"]
        rounds = tx.invocation(case_id, turn).get("no_progress_rounds", 0) if turn else 0
        return rounds >= STALL_ROUNDS and raw_span_visible(tx, case_id, actor, pin) and any(
            action["name"] == "read_cli" and action.get("result", {}).get("material_ref") == pin
            for _, batch in history[-rounds:] for action in batch
        )

    def publish(window):
        if result.get("reused") and window.get("_redelivered") and repeated_visible(window["material_ref"]):
            del window["text"], window["_redelivered"]
            window["raw_delivery"] = "ALREADY_VISIBLE"
        return {**result, **window}

    # Reuse verified prior windows without charging new raw bytes or rereading the archive.
    for _, events in reversed(history):
        for event in reversed(events):
            old = event.get("result")
            if (
                event["name"] not in OBSERVATION_READ_ACTIONS | {"read_cli"}
                or not isinstance(old, dict)
                or old.get("observation_id") != oid
                or old.get("start_byte") != 0
                or old.get("end_byte") != end
                or (end < raw.captured_bytes and not old.get("_next_window_end_byte"))
                or not old.get("material_ref")
            ):
                continue
            if "text" in old and verified_restore(tx, case_id, old, material) is not None:
                fields = (
                    "stream", "start_byte", "end_byte", "material_ref", "lines_read", "text",
                    "_archive_digest", "_archive_stamp", "_source_digest", "_slice_digest",
                    "_next_window_end_byte",
                )
                return publish({
                    **{key: old[key] for key in fields},
                    "raw_delivery": "ATTACHED",
                    "_redelivered": delivered_before(tx, case_id, actor, old),
                    "captured_bytes": raw.captured_bytes,
                    "next_byte": end if end < raw.captured_bytes else None,
                })
    return publish(first_window(tx, case_id, actor, oid, raw, end, store, material))
