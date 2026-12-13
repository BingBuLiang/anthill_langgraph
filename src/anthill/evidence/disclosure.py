"""Pin and revalidate the material actually disclosed in a historical model call."""

from collections.abc import Callable, Collection
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING, Never, Protocol

from anthill.evidence.epochs import ContextEpochs, EpochMatch
from anthill.evidence.status import ObservationStatus
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.observation_records import ObservationRecord, OutputStream
from anthill.evidence.ledger import InMemoryEvidenceLedger, InvalidationKind, source_observation_ids
from anthill.evidence.references import resolve_evidence
from anthill.evidence.selection import _epoch_match
from anthill.network.raw_outputs import RawOutputError
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

if TYPE_CHECKING:
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

type ArchivePin = tuple[str, OutputStream, str, int | None]


def material_digest(row) -> str:
    return sha256(dumps(row.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _denied() -> Never:
    raise PermissionDenied("MODEL_WIRE_HISTORY_SOURCE_UNAUTHORIZED")


def disclosed_records(
    tx: "DomainTransaction | None", case_id: str, *, ledger: InMemoryEvidenceLedger,
    observations: dict[str, ObservationRecord], observation_ids: set[str], evidence_ids: set[str],
    archive_ids: set[ArchivePin],
):
    """Resolve the exact roots and invalidations, without issuing new receipts."""
    read = (lambda key: tx.observation(case_id, key)) if tx else observations.get
    evidence = (
        {
            row.evidence_id: row
            for row in tx.evidence(case_id, include_invalid=True)
            if row.evidence_id in evidence_ids
        }
        if tx and evidence_ids
        else {key: ledger.get(key) for key in evidence_ids}
    )
    obs_keys = (
        observation_ids | source_observation_ids(tuple(row for row in evidence.values() if row))
        | {row.observation_id for row in evidence.values() if row}
    )
    raw_evidence = {f"ev:{key}:raw-cli" for key, *_ in archive_ids}
    invalidations = tx.invalidations if tx else lambda _, key: ledger.invalidations(key)
    if any(
        event.kind is not InvalidationKind.SUPERSEDED
        for key in raw_evidence | evidence_ids
        for event in invalidations(case_id, key)
    ):
        _denied()
    return {key: read(key) for key in obs_keys}, evidence



def initial_disclosed_records(
    tx: "DomainTransaction | None", case_id: str, *, ledger: InMemoryEvidenceLedger,
    committed: Collection[ObservationRecord], observations: set[str], evidence: set[str],
    permits: Callable[[ObservationRecord], bool], referenced_archives: set[tuple[str, str, str]],
) -> tuple[dict, dict]:
    """Keep historical normalized facts bound to the exact original, even after supersession."""
    if tx is not None:
        observation_rows = {ref: tx.observation(case_id, ref) for ref in observations}
        records = tx.evidence(case_id, include_invalid=True) if evidence else ()
        facts = {}
        for row in records:
            if row.evidence_id not in evidence:
                continue
            if any(event.kind is not InvalidationKind.SUPERSEDED
                   for event in tx.invalidations(case_id, row.evidence_id)):
                continue
            origin = tx.observation(case_id, row.observation_id)
            if origin is None or not permits(origin):
                continue
            # Projected normalized facts must still resolve to the
            # same original archive, even if a newer fact is current.
            digest = row.fact.get("stdout_digest") or row.fact.get("archive_digest")
            if digest is not None:
                referenced_archives.add((origin.observation_id, "stdout", digest))
            facts[row.evidence_id] = (row, origin)
    else:
        observation_rows = {row.observation_id: row for row in committed}
        facts = {
            row.evidence_id: (row, origin)
            for row in ledger.active_for_case(case_id)
            if row.evidence_id in evidence
            and (origin := observation_rows.get(row.observation_id)) is not None
            and permits(origin)
        }
    return ({
        ref: row for ref, row in observation_rows.items()
        if row is not None and permits(row)
    }, facts)


def verify_disclosed_archives(
    access, archive_ids: Collection[ArchivePin], *, archive_stamps: dict[tuple[str, str, str], tuple[int, ...]],
    error_code: str, on_archive_error: Callable[[str, OutputStream, str, RawOutputError], None] | None,
) -> None:
    """Resolve current authority on every use and reuse only a matching archive stamp."""
    for obs, stream, digest, size in archive_ids:
        row, raw = access.authorized_raw_ref(obs, stream)
        if raw.digest != digest or (size is not None and size != raw.captured_bytes):
            raise PermissionDenied(error_code)
        archive = access.store.raw_outputs(row.case_id)
        try:
            stamp = archive.archive_stamp(digest, raw.captured_bytes)
            key = obs, stream, digest
            if archive_stamps.get(key) != stamp:
                if raw.captured_bytes:
                    archive.read_capture(digest, raw.captured_bytes, account=lambda _: None)
                elif digest != sha256(b"").hexdigest():
                    raise PermissionDenied(error_code)
                archive_stamps[key] = stamp
        except RawOutputError as exc:
            if on_archive_error is not None:
                on_archive_error(obs, stream, digest, exc)
            raise


def verify_disclosed_material(
    access, committed_observations: Collection[ObservationRecord], *,
    archive_ids: set[ArchivePin], spans: set[str], receipts: set[str], topology_sources: set[str],
    archive_stamps: dict[tuple[str, str, str], tuple[int, ...]],
    recipient: Callable[[ObservationRecord], bool] | None,
    on_archive_error: Callable[[str, OutputStream, str, RawOutputError], None] | None,
) -> None:
    if archive_ids or spans or receipts:
        if access is None or not access.allow_text:
            _denied()
        verify_disclosed_archives(
            access, archive_ids, archive_stamps=archive_stamps,
            error_code="MODEL_WIRE_HISTORY_SOURCE_UNAUTHORIZED", on_archive_error=on_archive_error,
        )
        for ref in spans:
            _, row = access.resolve_span(ref, "history", current=True)
            if recipient is not None and not recipient(row):
                _denied()
        for ref in receipts:
            receipt = access.confirmed_stdout_receipt(ref)
            row = next((item for item in committed_observations
                        if receipt and item.observation_id == receipt.observation_id), None)
            if not receipt or (recipient is not None and (row is None or not recipient(row))):
                _denied()
    if topology_sources:
        # Structured Parser provenance may be resolved without granting
        # raw access. Only locators currently authorized by the existing
        # role resolver can justify replay.
        if access is None:
            _denied()
        resolve_topology = access.topology_sources()
        for ref in sorted(topology_sources):
            observation = resolve_topology(ref)
            row = next((item for item in committed_observations
                        if item.observation_id == observation), None)
            if observation is None or (recipient is not None and (row is None or not recipient(row))):
                _denied()


def freeze_disclosed_material(
    access, original, *, archive_ids: set[ArchivePin], spans: set[str],
    receipts: set[str], topology_sources: set[str],
):
    """Freeze exact observation and archive identities at delivery, independently of residency."""
    rows = dict(original[0])
    archives = set()
    for obs, stream, digest, size in archive_ids:
        row, archive = access.authorized_raw_ref(obs, stream)
        if archive.digest != digest or (size is not None and size != archive.captured_bytes):
            _denied()
        rows[obs] = row
        archives.add((obs, stream, digest, archive.captured_bytes))
    for ref in spans:
        span, row = access.resolve_span(ref, "history", current=True)
        rows[row.observation_id] = row
        _, archive = access.authorized_raw_ref(row.observation_id, span.stream)
        archives.add((row.observation_id, span.stream, archive.digest, archive.captured_bytes))
    for key in receipts:
        receipt = access.confirmed_stdout_receipt(key)
        if not receipt:
            _denied()
        row, archive = access.authorized_raw_ref(receipt.observation_id, "stdout")
        rows[row.observation_id] = row
        archives.add((row.observation_id, "stdout", archive.digest, archive.captured_bytes))
    if topology_sources:
        resolve = access.topology_sources()
        for ref in topology_sources:
            if not (origin := resolve(ref)):
                _denied()
            row, archive = access.authorized_raw_ref(origin, "stdout")
            rows[origin] = row
            archives.add((origin, "stdout", archive.digest, archive.captured_bytes))
    if any(row is None for row in rows.values()) or any(
        row is None for row in original[1].values()
    ):
        _denied()
    return (
        tuple(sorted((key, material_digest(row)) for key, row in rows.items())),
        tuple(sorted((key, material_digest(row)) for key, row in original[1].items())),
        tuple(sorted(archives)),
    )


def verify_report_disclosures(
    tx: "DomainTransaction", case_id: str, *, records: dict, observations: Collection[tuple[str, str]],
    evidence: Collection[tuple[str, str]], archives: Collection[tuple[str, OutputStream, str, int]],
    permit: Callable[[ObservationRecord], bool], epochs: dict, allow_raw: bool,
    read_capture: Callable[[str, int], None],
) -> None:
    """Check exact captured bytes and lineage without transferring the producer's receipts."""
    def deny() -> None:
        raise PermissionDenied("VERIFICATION_REPORT_DISCLOSURE_UNPROVEN")

    current_observations = {}
    for key, digest in observations:
        row = tx.observation(case_id, key)
        if (
            row is None or row.request is None or not row.matches_request(row.request)
            or material_digest(row) != digest or not permit(row)
            or any(value is not None and row.payload.get(key) not in (None, value)
                   for key, value in epochs.items())
        ):
            deny()
        current_observations[key] = row
    for key, digest in evidence:
        row = records.get(key)
        if row is None or row.observation_id not in current_observations or material_digest(row) != digest:
            deny()
        if any(event.kind is not InvalidationKind.SUPERSEDED
               for event in tx.invalidations(case_id, key)):
            deny()
    for obs, stream, digest, length in archives:
        row = current_observations.get(obs)
        if row is None or not allow_raw or not any(
            item.stream == stream and item.digest == digest and item.captured_bytes == length
            for item in row.raw_output_refs
        ) or any(event.kind is not InvalidationKind.SUPERSEDED
                 for event in tx.invalidations(case_id, f"ev:{obs}:raw-cli")):
            deny()
        if length:
            read_capture(digest, length)
        elif digest != sha256(b"").hexdigest():
            deny()


class _DisclosedFact(Protocol):
    """Only the material fields needed for disclosure checking, not a Workbench view."""

    @property
    def evidence_id(self) -> str: ...

    @property
    def active(self) -> bool: ...

    @property
    def epoch_match(self) -> EpochMatch: ...

    @property
    def fact(self) -> dict: ...


def delivered_scoping_facts(
    summaries: Collection[_DisclosedFact], wire: dict, batch: Collection[dict],
    *, confirmed: Callable[[str, object], bool] | None,
) -> set[str]:
    """Require current structured facts; topology support must match its source."""
    sent_evidence = {row["evidence_id"]: row["fact"] for row in wire.get("evidence_summary", [])
                     if row.get("fact")}
    retrieved = set(
        row.evidence_id for row in summaries
        if row.evidence_id in sent_evidence
        and row.active and row.epoch_match is EpochMatch.MATCH
        and row.fact.get("kind") != "raw_cli"
        and (row.fact.get("kind") != VRP_TOPOLOGY_FACT
             or sent_evidence[row.evidence_id] == row.fact)
    )
    for sent in batch:
        normalized = sent.get("normalized_evidence")
        if (
            isinstance(normalized, dict) and normalized.get("fact")
            and normalized["fact"].get("kind") != "raw_cli"
            and sent.get("active") is True and sent.get("epoch_match") == "MATCH"
            and (normalized["fact"].get("kind") != VRP_TOPOLOGY_FACT or confirmed is not None
                 and confirmed(normalized["evidence_id"], normalized["fact"]))
        ):
            retrieved.add(normalized["evidence_id"])
    return retrieved


def require_scoping_material(
    ref: str, *, case_id: str, epochs: ContextEpochs, ledger: InMemoryEvidenceLedger,
    observations: dict[str, ObservationRecord], delivered: Collection[str], access,
    permitted: Callable[[ObservationRecord], bool],
) -> None:
    """A raw lookup identifier cannot replace an actually delivered, substantive source."""
    if ref.startswith("span:"):
        _, observation = access.resolve_span(ref, "source_refs", delivered=True)
        if access.verified_span_source(ref) is None:
            raise ContractViolation("SCOPING_HANDOFF_SOURCE_UNAVAILABLE")
        if any(value is None or observation.payload.get(epoch) != value
               for epoch, value in epochs.model_dump().items()):
            raise ContractViolation("SCOPING_HANDOFF_SOURCE_STALE")
    elif ref.startswith("ev:"):
        row = ledger.get(ref)
        origin = observations.get(row.observation_id) if row is not None else None
        resolved, _ = resolve_evidence(
            case_id, "source_refs", ref, row, origin, epochs=epochs,
            active=not ledger.invalidations(ref), strict_epochs=True,
            permitted=permitted, delivered=ref in delivered,
        )
        if (not resolved.fact or resolved.fact.get("kind") == "raw_cli"
                or _epoch_match(resolved.version, epochs) is not EpochMatch.MATCH):
            raise ContractViolation("SCOPING_HANDOFF_SOURCE_STALE_OR_LOCATOR")
        if resolved.fact.get("stdout_digest") is not None or resolved.fact.get("archive_digest") is not None:
            if access.topology_sources()(ref) != resolved.observation_id:
                raise ContractViolation("SCOPING_HANDOFF_SOURCE_UNAVAILABLE")
    else:
        raise ContractViolation("SCOPING_HANDOFF_SOURCE_KIND_UNSUPPORTED")


def require_scoping_cues(
    cues: Collection[str], *, disclosed: Collection[Callable],
    permits: Callable[[ObservationRecord], bool], rows: Collection[ObservationRecord],
    ledger: InMemoryEvidenceLedger, epochs: ContextEpochs,
) -> None:
    try:
        if not disclosed:
            raise PermissionDenied("DELEGATION_PROVENANCE_UNAVAILABLE")
        for proof in disclosed:
            proof(permits)
        observations = {row.observation_id: row for row in rows}
        for cue in cues:
            if cue.startswith("ev:"):
                evidence = ledger.get(cue)
                row = observations.get(evidence.observation_id) if evidence else None
                if (evidence is None or ledger.invalidations(cue)
                        or _epoch_match(evidence.version, epochs) is not EpochMatch.MATCH):
                    raise PermissionDenied("DELEGATION_CUE_UNAVAILABLE")
            else:
                row = observations.get(cue)
            if row is None or not permits(row):
                raise PermissionDenied("DELEGATION_CUE_UNAVAILABLE")
    except (DomainError, RawOutputError):
        raise PermissionDenied("SCOPING_REQUEST_DISCLOSURE_UNPROVEN") from None


def scoping_material_refs(
    *, observations: Collection[ObservationRecord], ledger: InMemoryEvidenceLedger,
    case_id: str, permits: Callable[[ObservationRecord], bool], access,
) -> frozenset[str]:
    permitted = {
        row.observation_id for row in observations if permits(row)
    }
    evidence = {
        row.evidence_id for row in ledger.all_for_case(case_id)
        if row.observation_id in permitted
    }
    spans = {row.span_id for row in access.spans(limit=None)} if access else set()
    return frozenset(permitted | evidence | spans)


def delivered_material_observation(
    *, observations: Collection[ObservationRecord], ledger: InMemoryEvidenceLedger,
    case_id: str, permits: Callable[[ObservationRecord], bool], access,
    epochs: ContextEpochs, delivered_evidence: Collection[str],
) -> str | None:
    """Find current, useful material actually received by this Scoping invocation."""
    current_epochs = epochs.model_dump()
    current = {
        row.observation_id for row in observations
        if row.case_id == case_id and row.status is ObservationStatus.SUCCEEDED
        and row.error_code is None and permits(row)
        and all(value is not None and row.payload.get(key) == value
                for key, value in current_epochs.items())
    }
    verify_archive = access.topology_sources() if access is not None else None
    for record in ledger.active_for_case(case_id):
        if (
            record.evidence_id not in delivered_evidence
            or record.observation_id not in current
            or not record.fact or record.fact.get("kind") == "raw_cli"
            or _epoch_match(record.version, epochs) is not EpochMatch.MATCH
        ):
            continue
        if record.fact.get("stdout_digest") is not None and (
            verify_archive is None
            or verify_archive(record.evidence_id) != record.observation_id
        ):
            continue
        if (digest := record.fact.get("archive_digest")) is not None and (
            access is None or not isinstance(digest, str)
            or not access.projection_is_current(record)
            or not access.permits_topology_window(record.observation_id, digest)
        ):
            continue
        return record.observation_id
    if access is not None and verify_archive is not None:
        # Inspecting a Span delivers a stdout window through the same per-role Receipt path.
        for identity in reversed(access.receipts):
            if (
                (receipt := access.confirmed_stdout_receipt(identity)) is not None
                and receipt.observation_id in current
                and verify_archive(f"receipt:{identity}") == receipt.observation_id
            ):
                return receipt.observation_id
    return None
