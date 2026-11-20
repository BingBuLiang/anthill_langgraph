"""Append-only evidence and validity history."""

from collections.abc import Iterable
from datetime import UTC, datetime
from threading import Lock

from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord


class EvidenceInvalidation(StrictModel):
    evidence_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    recorded_at: AwareDatetime


class InMemoryEvidenceLedger:
    def __init__(self) -> None:
        self._records: dict[str, EvidenceRecord] = {}
        self._invalidations: dict[str, list[EvidenceInvalidation]] = {}
        self._lock = Lock()

    def append_once(self, record: EvidenceRecord) -> None:
        snapshot = record.model_copy(deep=True)
        with self._lock:
            previous = self._records.setdefault(record.evidence_id, snapshot)
            if previous != snapshot:
                raise ContractViolation(f"conflicting evidence ID: {record.evidence_id}")

    def get(self, evidence_id: str) -> EvidenceRecord | None:
        """Read a historical record, including evidence invalidated since collection."""
        with self._lock:
            record = self._records.get(evidence_id)
        return record.model_copy(deep=True) if record is not None else None

    def find(
        self, case_id: str, subject_key: str, *, include_invalid: bool = False
    ) -> tuple[EvidenceRecord, ...]:
        with self._lock:
            matches = tuple(
                record
                for record in self._records.values()
                if record.case_id == case_id
                and record.subject_key == subject_key
                and (include_invalid or record.evidence_id not in self._invalidations)
            )
        return tuple(record.model_copy(deep=True) for record in matches)

    def mark_invalid(self, evidence_id: str, reason: str) -> EvidenceInvalidation:
        with self._lock:
            if evidence_id not in self._records:
                raise KeyError(evidence_id)
            event = EvidenceInvalidation(
                evidence_id=evidence_id, reason=reason, recorded_at=datetime.now(UTC)
            )
            self._invalidations.setdefault(evidence_id, []).append(event)
        return event

    def invalidations(self, evidence_id: str) -> tuple[EvidenceInvalidation, ...]:
        with self._lock:
            return tuple(self._invalidations.get(evidence_id, ()))


def source_observation_ids(records: Iterable[EvidenceRecord]) -> frozenset[str]:
    """Group evidence spans by their original observation for independent-source counting."""
    return frozenset(record.observation_id for record in records)
