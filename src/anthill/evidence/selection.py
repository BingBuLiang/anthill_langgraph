"""Select evidence by source, capability and version without changing its authority."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

from anthill.evidence.epochs import ContextEpochs, EpochMatch
from anthill.evidence.status import ObservationStatus
from anthill.evidence.records import EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT


class ContextPackEvidence(Protocol):
    def active_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]: ...

    def get(self, evidence_id: str) -> EvidenceRecord | None: ...


def _normalized(values: Sequence[str | None]) -> set[str]:
    return {value.strip().casefold() for value in values if value and value.strip()}


def _epoch_match(
    actual: ContextEpochs | VersionAnchor | EvaluationContext | None, target: ContextEpochs
) -> EpochMatch:
    if actual is None:
        return EpochMatch.UNKNOWN
    pairs = ((actual.config_epoch, target.config_epoch), (actual.state_epoch, target.state_epoch))
    if any(observed and expected and observed != expected for observed, expected in pairs):
        return EpochMatch.MISMATCH
    if all(observed and expected for observed, expected in pairs):
        return EpochMatch.MATCH
    return EpochMatch.UNKNOWN


def _select_evidence(
    case_id: str,
    ledger: ContextPackEvidence,
    active: dict[str, EvidenceRecord],
    hints: set[str],
    source_refs: set[str],
    detail_ids: set[str] | None = None,
) -> list[EvidenceRecord]:
    records = [
        record
        for record in active.values()
        if (
            record.evidence_id in source_refs
            or (detail_ids is not None and record.evidence_id in detail_ids)
            or _evidence_matches(record, hints)
        )
    ]
    # An invalidated source remains useful for explaining provenance, but is marked inactive.
    for ref in sorted(source_refs - active.keys()):
        record = ledger.get(ref)
        if record is not None and record.case_id == case_id:
            records.append(record)
    return records


def _evidence_matches(record: EvidenceRecord, hints: set[str]) -> bool:
    """主体域命中即相关；原始回显按设备命中。

    证据与当前焦点是否相关只看它自己的主体键（以及原始回显的设备），
    不再按协议解析 `fact` 或依赖能力提供的额外匹配标识。
    """
    if hints & _normalized(_subject_parts(record.subject_key)):
        return True
    if record.fact.get("kind") == "raw_cli":
        return bool(hints & _normalized((record.fact.get("device"),)))
    return False


def _subject_parts(key: str) -> tuple[str, ...]:
    try:
        parts = json.loads(key)
    except ValueError:
        return (key, key)
    if isinstance(parts, list) and all(isinstance(part, str) for part in parts):
        return tuple(parts) if parts else (key, key)
    return (key, key)


def context_material_visibility(
    ledger: ContextPackEvidence, active_ids: set[str], epochs: ContextEpochs,
    scoped_observations: Mapping[str, ObservationRecord],
    topology_sources: Callable[[str], str | None] | None,
) -> Callable[[str], bool]:
    """Check the explicit source and epoch of each visible relation's material."""
    def context_material_visible(ref: str) -> bool:
        if ref.startswith(("span:", "receipt:")):
            return topology_sources is not None and topology_sources(ref) in scoped_observations
        if ref.startswith(("obs:", "observation:")):
            row = scoped_observations.get(ref.removeprefix("observation:"))
            return (
                row is not None and row.status is ObservationStatus.SUCCEEDED
                and all(row.payload.get(key) == value for key, value in epochs.model_dump().items())
            )
        row = ledger.get(ref)
        return (
            row is not None and ref in active_ids
            and (row.fact.get("kind") != VRP_TOPOLOGY_FACT
                 or topology_sources is not None and topology_sources(ref) in scoped_observations)
            and source_observation_ids((row,)) <= scoped_observations.keys()
            and row.version.config_epoch == epochs.config_epoch
            and row.version.state_epoch == epochs.state_epoch
        )

    return context_material_visible


def verification_evidence(
    records: Sequence[EvidenceRecord], rows: Sequence[ObservationRecord], *,
    epochs: ContextEpochs, fresh: Callable[[ObservationRecord], bool],
    projection_current: Callable[[EvidenceRecord], bool] | None,
) -> tuple[EvidenceRecord, ...]:
    """The caller provides only observations admitted under the current assignment."""
    observations = {
        row.observation_id for row in rows if row.status is ObservationStatus.SUCCEEDED and fresh(row)
    }
    return tuple(
        row for row in records
        if row.observation_id in observations and _epoch_match(row.version, epochs) is not EpochMatch.MISMATCH
        and (row.fact.get("kind") not in ROUTE_PROJECTION_KINDS
             or projection_current is not None and projection_current(row))
    )


def unavailable_verification_material(
    ref: str, *, ledger: InMemoryEvidenceLedger, observations: Sequence[ObservationRecord],
    permits: Callable[[ObservationRecord], bool], fresh: Callable[[ObservationRecord], bool],
    epochs: ContextEpochs,
) -> str:
    evidence = ledger.get(ref)
    if evidence is None:
        return "EVIDENCE_NOT_CURRENT"
    origin = next(
        (row for row in observations
         if row.observation_id == evidence.observation_id),
        None,
    )
    if origin is None:
        return "EVIDENCE_SOURCE_UNAVAILABLE"
    if not permits(origin):
        return "EVIDENCE_OUTSIDE_ASSIGNMENT"
    if (
        ledger.invalidations(ref) or not fresh(origin)
        or any(expected and origin.payload.get(name) != expected
               for name, expected in epochs.model_dump().items())
    ):
        return "EVIDENCE_STALE"
    return "EVIDENCE_PROJECTION_UNAVAILABLE"
