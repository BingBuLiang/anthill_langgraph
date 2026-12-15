"""Authorized observation locators and exact evidence metadata, never raw delivery grants."""

from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.references import evidence_pin

Source = tuple[EvidenceRecord, ObservationRecord, EvidenceSpan | None]


def evidence_metadata(case_id: str, pin: str, source: Source) -> dict | None:
    record, observation, span = source
    if (record.case_id != case_id or observation.case_id != case_id
            or observation.observation_id != record.observation_id):
        return None
    if span is None:
        if pin != f"{record.evidence_id}@{evidence_pin(record)}":
            return None
    elif span.span_id != pin or span.observation_id != observation.observation_id:
        return None

    # Preserve the actual scope and negative-proof conditions, not fact/payload
    # blobs. An observed absence is not a proof outside its recorded coverage.
    entry = record.model_dump(mode="json", exclude_none=True, include={
        "evidence_id", "observation_id", "subject_key", "version", "origin",
        "coverage", "source_span", "source_config_digest", "capability",
        "parser_version", "semantic_model_version",
    })
    entry.update(version_ref=pin, operation=observation.operation)
    if isinstance(record.fact.get("present"), bool):
        entry["present"] = record.fact["present"]
    if span is not None:
        capture = next((
            r for r in observation.raw_output_refs if r.stream == span.stream
            and r.digest == span.blob_digest and span.end_byte <= r.captured_bytes
        ), None)
        if capture is None:
            return None
        entry["span"] = span.model_dump(mode="json", exclude={"retained_by", "receipt_id"})
        entry["capture"] = capture.model_dump(mode="json", exclude={"digest", "stream"})
    return entry


def observation_index(observations, *, actor: str, verification: bool) -> list[dict]:
    """Temporary discovery list. Verification defaults to the actor's own observations."""
    return [
        {
            "observation_id": row.observation_id, "device": row.device,
            "operation": row.operation, "status": row.status.value,
            "truncated": row.truncated,
            **({"cli_status": row.payload["cli_status"]} if row.payload.get("cli_status") else {}),
        }
        for row in observations if not verification or row.initiator == actor
    ]


def evidence_catalog(records, observations, dependencies, resolve):
    """Merge source metadata without treating discoverability as delivery."""
    visible = {row["observation_id"] for row in observations}
    index = {row["version_ref"]: row for row in dependencies}
    for record in records:
        if record.observation_id not in visible:
            continue
        pin = resolve(record.evidence_id)
        if pin and pin not in index:
            index[pin] = {
                "version_ref": pin, "evidence_id": record.evidence_id,
                "observation_id": record.observation_id, "subject_key": record.subject_key,
                "coverage": record.coverage.model_dump(mode="json"),
            }
    return list(index.values())
