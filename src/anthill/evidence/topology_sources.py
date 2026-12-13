"""Verify a topology source against the authorized capture and current epochs."""

import re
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
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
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
    events = {
        f"receipt:{item['payload'].get('receipt_id')}": item["payload"]
        for item in journal if item.get("kind") == "evidence_window_delivered"
        and item["payload"].get("substantive")
    }
    events.update({row["evidence_ref"]: row for row in tuple(events.values()) if row.get("evidence_ref")})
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
            observation_id, digest, start, end = locator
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
        if locator is not None and not 0 <= start < end <= raw.captured_bytes:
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
        if data is None or (window is not None and sha256(data[start:end]).hexdigest() != slice_digest):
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


HARD_SOURCE_ERRORS = {
    "DIAGNOSIS_READ_SCOPE_CHANGED", "TOPOLOGY_CONTEXT_CHANGED", "MODEL_CASE_CONTEXT_CHANGED",
    "DIAGNOSIS_READ_EVIDENCE_CHANGED", "EVIDENCE_ACCESS_DEADLINE", "SCOPING_DEADLINE",
    "RAW_OUTPUT_ARCHIVE_FAILED", "TOPOLOGY_SOURCE_ARCHIVE_CHANGED",
}


def assertion_basis(
    refs: Collection[str], *, access, material_cache: dict, delivered_evidence: Collection[str],
    roots: dict[str, ObservationRecord], active: dict[str, EvidenceRecord], before_epochs: ContextEpochs,
    current: Callable[[ObservationRecord | None], bool],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[Window, ...]]] | dict[str, JsonValue]:
    """Bind only current, actually delivered facts and exact byte windows to this assertion."""
    snapshots: dict[str, tuple[str, ...]] = {}
    windows: dict[str, tuple[Window, ...]] = {}

    def unavailable_source(field: str, ref: str) -> dict[str, JsonValue]:
        hint = (
            "This is an observation lookup reference, not the evidence for this item. "
            "Use the matching window's evidence_ref/source_ref, or use look to restore the relevant range."
            if ref.startswith("obs:") else
            "Use a current, delivered normalized fact or an evidence_ref/source_ref for the supporting "
            "stdout window. If it is not visible, use look to retrieve it before citing."
        )
        return {
            "status": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_UNAVAILABLE",
            "field_path": field, "detail": hint,
        }

    for index, ref in enumerate(refs):
        field = f"basis_refs[{index}]"
        if ref.startswith(("receipt:", "span:")) and access is not None:
            try:
                selected = access.scoping_assertion_windows((ref,), material_cache)
            except (ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                if str(exc).partition(":")[0] in HARD_SOURCE_ERRORS:
                    raise
                return unavailable_source(field, ref)
            if not selected or any(
                roots.get(row.observation_id) != row or not current(row) for row, *_ in selected
            ):
                return unavailable_source(field, ref)
            windows[ref] = selected
            snapshots[ref] = tuple(sorted({row.observation_id for row, *_ in selected}))
            continue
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
        raw_digest = record.fact.get("stdout_digest") or record.fact.get("archive_digest")
        if raw_digest is not None and (
            access is None or not isinstance(raw_digest, str)
            or not access.permits_topology_window(record.observation_id, raw_digest)
            or record.fact.get("archive_digest") is not None and not access.projection_is_current(record)
        ):
            return unavailable_source(field, ref)
        snapshots[ref] = sources
    return snapshots, windows


def recheck_assertion_basis(
    tx: DomainTransaction, case_id: str, *, access, material_cache: dict,
    snapshots: dict[str, tuple[str, ...]], windows: dict[str, tuple[Window, ...]],
    roots: dict[str, ObservationRecord], cited_evidence: dict[str, EvidenceRecord],
    current: Callable[[ObservationRecord | None], bool],
) -> None:
    """Repeat identity, validity and archive checks inside the actual committing transaction."""
    if cited_evidence and {
        row.evidence_id: row for row in tx.evidence(case_id) if row.evidence_id in cited_evidence
    } != cited_evidence:
        raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")
    for ref, ids in snapshots.items():
        if tx.invalidations(case_id, ref) or any(
            tx.observation(case_id, oid) != roots[oid] or not current(roots[oid]) for oid in ids
        ):
            raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")
    if access is not None and windows:
        for ref, selected in windows.items():
            if access.scoping_assertion_windows((ref,), material_cache, recheck_only=True) != selected:
                raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")


def removal_basis(
    refs: Collection[str], field: str, *, access, observed: dict[str, ObservationRecord],
    evidence: dict[str, EvidenceRecord], lookup: Callable[[str], EvidenceRecord | None],
    topology_sources: Callable[[str], str | None] | None, delivered_evidence: Collection[str],
    permits: Callable[[ObservationRecord], bool], devices: frozenset[str],
    current: Callable[[ObservationRecord | None], bool],
) -> dict[str, tuple[str, ...]]:
    """Resolve every proposed source to the actual delivered material and its observation roots."""
    material_roots: dict[str, tuple[str, ...]] = {}

    def delivered(ref: str, field: str) -> None:
        record = evidence.get(ref)
        if record is not None and record.fact.get("kind") != "raw_cli":
            roots = tuple(sorted(source_observation_ids((record,))))
            if not roots or any(
                (row := observed.get(root)) is None or not permits(row) or row.device.upper() not in devices
                for root in roots
            ):
                raise PermissionDenied(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: outside current authorization")
            if not all(current(observed.get(root)) for root in roots):
                raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: stale or inapplicable source")
            if ref not in delivered_evidence:
                raise ContractViolation(
                    f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: source metadata is not a delivered fact. "
                    "Use a displayed fact from evidence_summary or inspect authorized evidence."
                )
            if record.fact.get("stdout_digest") is not None and (
                topology_sources is None or topology_sources(ref) != record.observation_id
            ):
                raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: archive or scope no longer matches")
            if (digest := record.fact.get("archive_digest")) is not None and (
                not isinstance(digest, str) or access is None or not access.projection_is_current(record)
                or not access.permits_topology_window(record.observation_id, digest)
            ):
                raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}")
            material_roots[ref] = roots
            return
        if ref.startswith("ev:") and lookup(ref) is not None and record is None:
            raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: evidence is invalidated")
        if access is not None and ref.startswith("span:"):
            span, row = access.resolve_span(ref, field, delivered=True)
            if current(row) and access.permits_topology_window(row.observation_id, span.blob_digest):
                material_roots[ref] = (row.observation_id,)
                return
        if re.fullmatch(r"(?:[0-9a-f]{32}|[0-9a-f]{64})", ref):
            ref = f"receipt:{ref}"
        if ref.startswith("receipt:") and not re.fullmatch(r"receipt:(?:[0-9a-f]{32}|[0-9a-f]{64})", ref):
            raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: malformed Receipt. Copy source_ref.")
        if access is not None and ref.startswith(("receipt:", "obs:")):
            refs = access.delivered_answer_receipts(ref)
            if ref.startswith("obs:") and len(refs) > 1:
                raise ContractViolation(f"TOPOLOGY_SOURCE_WINDOW_AMBIGUOUS at {field}")
            for confirmed in refs:
                receipt = access.confirmed_stdout_receipt(confirmed)
                if receipt is None or not current(observed.get(receipt.observation_id)):
                    raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: stale or outside authorization")
                if topology_sources is None or topology_sources(confirmed) != receipt.observation_id:
                    raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: archive no longer matches")
                material_roots[confirmed] = (receipt.observation_id,)
            if refs:
                return
            detail = access.topology_receipt_problem(ref) if ref.startswith("receipt:") else (
                "No eligible window was delivered for the observation. Use a delivered source_ref."
            )
            raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: {detail}")
        raise ContractViolation(
            f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: use a delivered fact ID, source_ref or retained span."
        )

    if not refs:
        raise ContractViolation(f"TOPOLOGY_SOURCE_REQUIRED at {field}: supply a non-empty applicable basis")
    for index, ref in enumerate(refs):
        delivered(ref, f"{field}.basis_refs[{index}]")
    return material_roots


def require_removal_coverage(
    material_roots: dict[str, tuple[str, ...]], field: str, *,
    evidence: dict[str, EvidenceRecord], observed: dict[str, ObservationRecord],
    stdout_coverage: Callable | None,
) -> None:
    """A partial fact or any undelivered stdout hole cannot support a retraction."""
    for material_ref in sorted(material_roots):
        record = evidence.get(material_ref)
        if record is not None and record.fact.get("kind") == VRP_TOPOLOGY_FACT:
            raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_COMPLETE_MATERIAL at {field}")
        for root in material_roots[material_ref]:
            observation = observed[root]
            stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
            if observation.truncated or (stdout and (stdout.truncated or not stdout.capture_complete)):
                raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_COMPLETE_MATERIAL at {field}")
            if stdout and not material_ref.startswith("ev:"):
                coverage = stdout_coverage(root, expected_digest=stdout.digest) if stdout_coverage else None
                if coverage is None or coverage["unread_ranges"]:
                    raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_DELIVERED_COVERAGE at {field}")


def recheck_removal_basis(
    tx: DomainTransaction, case_id: str, *, material_roots: dict[str, tuple[str, ...]],
    observed: dict[str, ObservationRecord], topology_sources: Callable[[str], str | None] | None,
) -> None:
    for ref, roots in material_roots.items():
        if tx.invalidations(case_id, ref):
            raise ContractViolation("TOPOLOGY_SOURCE_CHANGED")
        if any(tx.observation(case_id, root) != observed[root] for root in roots):
            raise ContractViolation("TOPOLOGY_SOURCE_CHANGED")
        if ref.startswith(("span:", "receipt:")) and (
            topology_sources is None or not topology_sources(ref)
        ):
            raise ContractViolation("TOPOLOGY_SOURCE_CHANGED")


def require_removal_sources(
    tx: DomainTransaction, case_id: str, *, material: Collection[str], epochs: ContextEpochs,
    permits: Callable[[ObservationRecord], bool], access,
) -> None:
    """Check all current roots, receipts and raw archive versions before acknowledging a change."""
    facts = {
        row.evidence_id: row for row in tx.evidence(case_id) if row.evidence_id in material
    }
    for row in facts.values():
        roots = source_observation_ids((row,))
        if not roots or any(
            (source := tx.observation(case_id, ref)) is None
            or source.status is not ObservationStatus.SUCCEEDED
            or not permits(source)
            or any(source.payload.get(key) != value
                   for key, value in epochs.model_dump().items())
            for ref in roots
        ):
            raise PermissionDenied("SCOPING_REMOVAL_ACK_SOURCE_UNAVAILABLE")
    resolve = access.topology_sources()
    for ref in material:
        if ref.startswith(("receipt:", "span:")):
            allowed = resolve(ref) is not None
        elif (row := facts.get(ref)) is not None:
            digest = row.fact.get("archive_digest")
            allowed = (
                (row.fact.get("stdout_digest") is None or resolve(ref) == row.observation_id)
                and (digest is None or isinstance(digest, str) and access.projection_is_current(row)
                     and access.permits_topology_window(row.observation_id, digest))
            )
        else:
            allowed = False
        if not allowed:
            raise PermissionDenied("SCOPING_REMOVAL_ACK_SOURCE_UNAVAILABLE")
