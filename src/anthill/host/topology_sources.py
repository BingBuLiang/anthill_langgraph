"""Verify a topology source against the authorized capture and current epochs."""

from collections.abc import Callable, Collection
from hashlib import sha256

from pydantic import JsonValue

from anthill.evidence.citations import Window
from anthill.evidence.ledger import source_observation_ids
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.case.records import CaseRecord
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.status import ObservationStatus
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.network.errors import UnsupportedCapability
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.observation_records import ObservationRecord, OutputStream, RawOutputRef
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.cli_topology import source_locator
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES, MAX_WINDOW_BYTES
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT


def topology_source_lookup(
    store: SQLiteDomainStore, case: CaseRecord, trace: DiagnosisTrace, epochs: ContextEpochs,
    *, allow_text: bool, scan_limit: int,
    permits_observation: Callable[[ObservationRecord], bool] | None = None,
    permits_raw: Callable[[ObservationRecord, OutputStream], bool] | None = None,
    observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
) -> Callable[[str], str | None]:
    """Verify committed provenance once per projection, without granting delivery rights."""
    remaining = min(MAX_CAPTURE_BYTES, scan_limit)
    captures: dict[tuple[str, int], bytes | None] = {}
    roots: dict[str, tuple[ObservationRecord, RawOutputRef] | None] = {}
    resolved: dict[str, str | None] = {}
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(case.case_id) if trace.case_id == case.case_id else ()
    events: dict[str, dict] = {}
    for item in journal:
        payload = item.get("payload")
        if (item.get("kind") != "evidence_window_delivered" or not isinstance(payload, dict)
                or not payload.get("substantive")):
            continue
        if isinstance(receipt := payload.get("receipt_id"), str):
            events[f"receipt:{receipt}"] = payload
        if isinstance(pin := payload.get("evidence_ref"), str):
            events[pin] = payload
    evidence: dict[str, EvidenceRecord] | None = None
    raw_store = store.raw_outputs(case.case_id)

    def scan(count: int) -> None:
        nonlocal remaining
        if count > remaining:
            raise ContractViolation("TOPOLOGY_PROVENANCE_SCAN_LIMIT")
        remaining -= count

    def capture(observation_id: str) -> tuple[ObservationRecord, RawOutputRef] | None:
        if observation_id not in roots:
            roots[observation_id] = None
            row, raw = store.authorized_raw_ref(case, observation_id, "stdout")
            if (
                row.status is not ObservationStatus.SUCCEEDED
                or permits_observation is not None and not permits_observation(row)
                or permits_raw is not None and not permits_raw(row, "stdout")
                or observation_is_fresh is not None and not observation_is_fresh(row)
            ):
                return None
            with store.transaction(write=False) as tx:
                if tx.invalidations(case.case_id, f"ev:{observation_id}:raw-cli"):
                    return None
            roots[observation_id] = row, raw
        return roots[observation_id]

    def verify(ref: str) -> str | None:
        nonlocal evidence
        window = None
        event = None
        locator = source_locator(ref)
        structured = locator is not None
        if locator is not None:
            observation_id, digest, _, _ = locator
        elif ref.startswith("ev:"):
            if evidence is None:
                with store.transaction(write=False) as tx:
                    evidence = {item.evidence_id: item for item in tx.evidence(case.case_id)}
            record = evidence.get(ref)
            if record is None:
                return None
            structured = record.fact.get("kind") == VRP_TOPOLOGY_FACT
            if not (structured or allow_text):
                return None
            observation_id = record.observation_id
            digest = record.fact.get("stdout_digest" if structured else "archive_digest")
        elif not allow_text:
            return None
        elif event := events.get(ref):
            if event.get("stream") != "stdout":
                return None
            observation_id, digest = event.get("observation_id"), event.get("blob_digest")
            window = event.get("start_byte"), event.get("end_byte"), event.get("slice_digest")
        elif ref.startswith("span:"):
            with store.transaction(write=False) as tx:
                span = tx.span(case.case_id, ref)
            if span is None or span.stream != "stdout":
                return None
            observation_id, digest = span.observation_id, span.blob_digest
            window = span.start_byte, span.end_byte, span.slice_digest
        else:
            return None
        if not isinstance(observation_id, str) or not (source := capture(observation_id)):
            return None
        row, raw = source
        if raw.digest != digest or (event and any(
            key in event and event[key] != row.payload.get(key) for key in ContextEpochs.model_fields
        )):
            return None
        if locator is not None and not 0 <= locator[2] < locator[3] <= raw.captured_bytes:
            return None
        if not structured and any(
            new is not None and (old := row.payload.get(name)) is not None and new != old
            for name, new in epochs.model_dump().items()
        ):
            return None
        if window is not None:
            start, end, slice_digest = window
            if type(start) is not int or type(end) is not int or not (
                0 <= start < end <= raw.captured_bytes and end - start <= MAX_WINDOW_BYTES
            ):
                return None
        key = raw.digest, raw.captured_bytes
        if key not in captures:
            captures[key] = None
            if raw.captured_bytes <= remaining:
                captures[key] = raw_store.read_capture(*key, account=scan)
        data = captures[key]
        if data is None:
            return None
        if window is not None:
            start, end, slice_digest = window
            if sha256(data[start:end]).hexdigest() != slice_digest:
                return None
        return observation_id

    def resolve(ref: str) -> str | None:
        if ref not in resolved:
            try:
                resolved[ref] = verify(ref)
            except (BudgetExceeded, PermissionDenied, ContractViolation, UnsupportedCapability):
                resolved[ref] = None
        return resolved[ref]

    return resolve


def assertion_basis(
    refs: Collection[str], *, delivered_evidence: Collection[str],
    roots: dict[str, ObservationRecord], active: dict[str, EvidenceRecord], before_epochs: ContextEpochs,
    current: Callable[[ObservationRecord | None], bool],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[Window, ...]]] | dict[str, JsonValue]:
    """Bind only current, actually delivered facts and exact byte windows to this assertion."""
    snapshots: dict[str, tuple[str, ...]] = {}
    windows: dict[str, tuple[Window, ...]] = {}

    def unavailable_source(field: str, ref: str) -> dict[str, JsonValue]:
        hint = (
            "This is an observation lookup reference, not the evidence for this item. "
            "Use the matching window's evidence_ref/source_ref, or use restore_evidence to restore the relevant range."
            if ref.startswith("obs:") else
            "Use a current, delivered normalized fact or an evidence_ref/source_ref for the supporting "
            "stdout window. If it is not visible, use restore_evidence to retrieve it before citing."
        )
        return {
            "status": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_UNAVAILABLE",
            "field_path": field, "detail": hint,
        }

    for index, ref in enumerate(refs):
        field = f"basis_refs[{index}]"
        record = active.get(ref)
        if ref not in delivered_evidence or record is None or record.fact.get("kind") == "raw_cli":
            return unavailable_source(field, ref)
        sources = tuple(sorted(source_observation_ids((record,))))
        if (
            not record.fact or not sources or not all(current(roots.get(root)) for root in sources)
            or (record.version.config_epoch, record.version.state_epoch) != (
                before_epochs.config_epoch, before_epochs.state_epoch,
            )
        ):
            return unavailable_source(field, ref)
        # A fact alone does not attest delivery of a digest-addressed raw window.
        if record.fact.get("stdout_digest") is not None or record.fact.get("archive_digest") is not None:
            return unavailable_source(field, ref)
        snapshots[ref] = sources
    return snapshots, windows
