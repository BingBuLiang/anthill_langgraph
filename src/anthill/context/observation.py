"""Authorized observation and span locators. Metadata is not a delivery receipt."""


from anthill.context.feedback import STALL_ROUNDS
from anthill.evidence.coverage import range_gaps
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
    if (observation is None or span is None or observation.case_id != case_id
            or span.span_id != pin or span.observation_id != observation.observation_id):
        return None
    return {
        "version_ref": pin, "observation_id": span.observation_id,
        "stream": span.stream, "line_range": [span.start_line, span.end_line],
        "device": observation.device, "command": observation.command,
        "origin": observation.origin.value,
        "collected_at": observation.collected_at.isoformat(),
        "current_citation": False,
    }


def recoverable_observations(case, observations, candidates):
    # Candidates already come from the reassigned investigation; authorize each
    # historical capture without treating its unknown version as current.
    return {row.observation_id for row in observations
            if row.observation_id in candidates and authorized_stdout(case, row)}


def observation_index(observations, *, actor: str, verification: bool, inherited=()) -> list[dict]:
    """Temporary discovery list. Verification defaults to the actor's own observations."""
    return [
        {
            "observation_id": row.observation_id, "device": row.device,
            "command": row.command, "origin": row.origin.value,
            "status": row.status.value, "collected_at": row.collected_at.isoformat(),
            **({"error": row.error} if row.error is not None else {}),
        }
        for row in observations if not verification or row.observation_id in inherited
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
        row = {key: item[key] for key in ("observation_id", "device", "command", "origin", "error", "source_in")
               if key in item}
        if "status" in item:
            row["status"] = item["status"]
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
    material,
) -> dict:
    """Publish an authorized first stdout window without creating an evidence span."""
    if not allow_model_raw_output or store is None:
        return result
    result = {key: value for key, value in result.items() if key != "archived_stdout"}
    case = tx.get(case_id)
    oid = observation.observation_id
    raw = next((item for item in observation.outputs if item.stream == "stdout"), None)

    if (
        not authorized_stdout(case, observation)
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
