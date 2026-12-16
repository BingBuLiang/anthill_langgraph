"""Authorized observation and span locators. Metadata is not a delivery receipt."""


from anthill.case.records import current_epochs
from anthill.evidence.sources import verified_restore
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, ObservationRecord
from anthill.evidence.pool import EvidenceSpan
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.windows import first_window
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


def observation_index(observations, *, actor: str, verification: bool) -> list[dict]:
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
        for row in observations if not verification or row.initiator == actor
    ]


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
    end = min(raw.captured_bytes, MAX_WINDOW_BYTES)
    # Reuse verified prior windows without charging new raw bytes or rereading the archive.
    for _, events in reversed(tx.history(case_id, actor)):
        for event in reversed(events):
            old = event.get("result")
            if (
                event["name"] not in OBSERVATION_READ_ACTIONS | {"read_cli"}
                or not isinstance(old, dict)
                or old.get("observation_id") != oid
                or old.get("start_byte") != 0
                or old.get("end_byte") != end
                or not old.get("material_ref")
            ):
                continue
            if "text" in old and verified_restore(tx, case_id, old, material) is not None:
                visible = raw_span_visible(tx, case_id, actor, old["material_ref"])
                fields = ("stream", "start_byte", "end_byte", "material_ref", "lines_read")
                if not visible:
                    fields += ("text", "_archive_digest", "_archive_stamp", "_source_digest", "_slice_digest")
                return {
                    **result,
                    **{key: old[key] for key in fields},
                    "raw_delivery": "ALREADY_VISIBLE" if visible else "ATTACHED",
                    "captured_bytes": raw.captured_bytes,
                    "next_byte": end if end < raw.captured_bytes else None,
                }
    return {**result, **first_window(tx, case_id, actor, oid, raw, end, store, material)}
