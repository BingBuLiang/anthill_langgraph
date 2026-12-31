"""Authorized observation and span locators. Metadata is not a delivery receipt."""


from collections import Counter

from anthill.context.feedback import STALL_ROUNDS
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.working_set_facts import read_attempts
from anthill.evidence.raw_outputs import RawOutputError
from anthill.evidence.sources import verified_restore
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, ObservationRecord
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.windows import delivered_before, first_window
from anthill.host.history import raw_span_visible
from anthill.host.policy import authorized_stdout


def recoverable_observations(case, observations, candidates):
    # Candidates already come from the reassigned investigation; authorize each
    # historical capture without treating its unknown version as current.
    return {row.observation_id for row in observations
            if row.observation_id in candidates and authorized_stdout(case, row)}


def observation_index(observations, *, actor: str, verification: bool, inherited=()) -> list[dict]:
    """List observations already authorized for discovery in the current case."""
    return [
        {
            "observation_id": row.observation_id, "device": row.device,
            "command": row.command, "origin": row.origin.value,
            "status": row.status.value, "collected_at": row.collected_at.isoformat(),
            **({"total_lines": raw.total_lines, "truncated": raw.truncated}
               if (raw := next((r for r in row.outputs if r.stream == "stdout"), None))
               else {}),
            **({"error": row.error} if row.error is not None else {}),
        }
        for row in observations
    ]


def observation_ranges(tx, case_id, actor, observations, view):
    """Project current and confirmed historical stdout coverage, scoped to each capture."""
    if not view.get("observation_summary"):
        return
    rows = {row.observation_id: row for row in observations}
    live = []
    for oid, stream, start, end, _ in view["source_revision"]["presentation"]["resident"]:
        row = rows.get(oid)
        raw = next((r for r in row.outputs if r.stream == stream), None) if row else None
        if raw and stream == "stdout" and 0 <= start < end <= raw.captured_bytes:
            live.append(Span(Source(case_id, oid, raw.digest, stream), start, end))
    delivered = Ranges(span for attempt in read_attempts(tx, case_id, actor)
                       for span in attempt.actual.spans)
    current = Ranges(live)
    archive = tx.raw_outputs(case_id)
    for item in view.get("observation_summary", ()):
        item["visible_ranges"] = []
        item["delivered_ranges"] = []
        row = rows[item["observation_id"]]
        raw = next((r for r in row.outputs if r.stream == "stdout"), None)
        if not raw:
            continue
        source = Source(case_id, row.observation_id, raw.digest, "stdout")
        for field, ranges in (("visible_ranges", current), ("delivered_ranges", delivered)):
            lines = []
            for span in ranges.spans:
                if span.source != source:
                    continue
                try:
                    first, last, _ = archive.window_lines(raw, span.start, span.end)
                    a, _ = archive.line_range(raw.digest, raw.captured_bytes, first, first,
                                              index_digest=raw.index_digest, total_lines=raw.total_lines)
                    _, b = archive.line_range(raw.digest, raw.captured_bytes, last, last,
                                              index_digest=raw.index_digest, total_lines=raw.total_lines)
                except RawOutputError:
                    continue
                first += a < span.start
                last -= b > span.end
                if first <= last:
                    if lines and first <= lines[-1][1] + 1:
                        lines[-1][1] = max(lines[-1][1], last)
                    else:
                        lines.append([first, last])
            if lines:
                item[field] = lines


def visible_observations(summary):
    """Group authorized locators only at the model boundary. Keep each capture's ranges."""
    sources = {}
    for row in summary:
        # A light checkpoint shares identity only, never status or reading history.
        sources[row["observation_id"]] = (
            sources[row["source_in"]] if "source_in" in row else (row["device"], row["command"])
        )
    counts = Counter(sources.values())
    groups = {}
    for row in summary:
        oid = row["observation_id"]
        device, command = sources[oid]
        item = {"observation_id": oid, "command": command}
        if "total_lines" in row:
            item["total_lines"] = row["total_lines"]
        if row.get("status") != "SUCCEEDED" and "status" in row:
            item["status"] = row["status"]
        for key in ("truncated", "error", "visible_ranges", "delivered_ranges"):
            if row.get(key):
                item[key] = row[key]
        # Retain chronology for live reads, repeated commands and exceptional captures.
        if (not row.get("_static") or counts[device, command] > 1 or "status" in item
                or "error" in item or "truncated" in item or not item.get("total_lines")):
            for key in ("origin", "collected_at"):
                if key in row:
                    item[key] = row[key]
        groups.setdefault(device, []).append(item)
    return groups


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
