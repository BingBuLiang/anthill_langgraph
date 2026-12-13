"""Pin and revalidate the material actually disclosed in a historical model call."""

from collections.abc import Callable, Collection
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING, Never

from anthill.contracts.context_pack import EpochMatch, EvidenceSummary
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.observations import ObservationRecord, OutputStream
from anthill.evidence.ledger import InMemoryEvidenceLedger, InvalidationKind, source_observation_ids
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
        for obs, stream, digest, size in archive_ids:
            row, raw = access.authorized_raw_ref(obs, stream)
            if raw.digest != digest or (size is not None and size != raw.captured_bytes):
                _denied()
            archive = access.store.raw_outputs(row.case_id)
            try:
                stamp = archive.archive_stamp(digest, raw.captured_bytes)
                key = obs, stream, digest
                if archive_stamps.get(key) != stamp:
                    if raw.captured_bytes:
                        archive.read_capture(digest, raw.captured_bytes, account=lambda _: None)
                    elif digest != sha256(b"").hexdigest():
                        _denied()
                    archive_stamps[key] = stamp
            except RawOutputError as exc:
                if on_archive_error is not None:
                    on_archive_error(obs, stream, digest, exc)
                raise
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


def delivered_scoping_facts(
    summaries: Collection[EvidenceSummary], wire: dict, batch: Collection[dict],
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
