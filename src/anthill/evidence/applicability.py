"""Objective single-record time/version checks and configuration source identity.

These checks describe material, not whether a claim is proven or which evidence
an Agent may consider. Historical and unknown materials can still be retrieved
subject to access policy. Query execution windows do not establish validity.
"""

from enum import StrEnum

from anthill.evidence.status import TargetTimeSemantics
from anthill.evidence.records import EvaluationContext, EvidenceRecord


class EvidenceApplicability(StrEnum):
    APPLICABLE = "APPLICABLE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNKNOWN = "UNKNOWN"


def assess_applicability(
    record: EvidenceRecord,
    evaluation: EvaluationContext,
    *,
    case_id: str,
    subject_key: str,
    parser_version: str | None = None,
) -> EvidenceApplicability:
    """Compare one record with an explicitly supplied evaluation context."""
    return assess_applicability_detail(
        record, evaluation, case_id=case_id, subject_key=subject_key,
        parser_version=parser_version,
    )[0]


def assess_applicability_detail(
    record: EvidenceRecord,
    evaluation: EvaluationContext,
    *,
    case_id: str,
    subject_key: str,
    parser_version: str | None = None,
    config_only: bool = False,
) -> tuple[EvidenceApplicability, str | None]:
    """Return the existing applicability verdict and its first decisive cause."""
    no = EvidenceApplicability.NOT_APPLICABLE
    unknown = EvidenceApplicability.UNKNOWN
    if record.case_id != case_id:
        return no, "APPLICABILITY.CASE_MISMATCH"
    if record.subject_key != subject_key:
        return no, "APPLICABILITY.SUBJECT_MISMATCH"
    temporal = _temporal_alignment(record, evaluation)
    if temporal is no:
        return no, "APPLICABILITY.TEMPORAL_MISMATCH"
    if parser_version is not None and record.parser_version != parser_version:
        return no, "APPLICABILITY.PARSER_UNSUPPORTED"
    pairs = ((record.version.config_epoch, evaluation.config_epoch),)
    if not config_only:
        pairs += ((record.version.state_epoch, evaluation.state_epoch),)
    elif evaluation.config_epoch is None:
        # With no explicit target, a config snapshot still needs its own anchored version.
        pairs = ((record.version.config_epoch, record.version.config_epoch),)
    version = _compare_versions(*pairs)
    model = _compare_versions((record.semantic_model_version, evaluation.semantic_model_version))
    if version is no:
        return no, "APPLICABILITY.VERSION_CONFLICT"
    if model is no:
        return no, "APPLICABILITY.SEMANTIC_MODEL_MISMATCH"
    if version is unknown or model is unknown:
        return unknown, "APPLICABILITY.VERSION_UNKNOWN"
    if temporal is unknown or (
        config_only and evaluation.target_time_end is not None
        and evaluation.target_time_semantics is TargetTimeSemantics.HOLDS_THROUGHOUT
    ):
        return unknown, "APPLICABILITY.TEMPORAL_UNKNOWN"
    return EvidenceApplicability.APPLICABLE, None


def config_snapshot_applies(
    record: EvidenceRecord, evaluation: EvaluationContext, *, semantic_model_version: str
) -> bool:
    """Check a config-only snapshot against time and any explicit config epoch.

    Runtime state epochs do not identify configuration. A configured target epoch
    requires a matching attestation. Current evidence is selected by the ledger.
    """
    config_evaluation = evaluation.model_copy(
        update={"semantic_model_version": semantic_model_version}
    )
    verdict, _ = assess_applicability_detail(
        record, config_evaluation, case_id=record.case_id, subject_key=record.subject_key,
        config_only=True,
    )
    return verdict is EvidenceApplicability.APPLICABLE



def _temporal_alignment(
    record: EvidenceRecord, evaluation: EvaluationContext,
) -> EvidenceApplicability:
    """Compare observation timestamps; never infer continuous validity from collection."""
    start = evaluation.target_time
    end = evaluation.target_time_end
    if evaluation.target_time_semantics is TargetTimeSemantics.HOLDS_THROUGHOUT:
        # A point sample, even when captured over the entire requested interval,
        # does not establish that the fact held throughout that interval.
        return EvidenceApplicability.UNKNOWN
    if start is None:
        return EvidenceApplicability.APPLICABLE
    if end is None:
        return (EvidenceApplicability.APPLICABLE
                if record.version.observed_at == start
                else EvidenceApplicability.NOT_APPLICABLE)
    return (EvidenceApplicability.APPLICABLE
            if start <= record.version.observed_at <= end
            else EvidenceApplicability.NOT_APPLICABLE)


def _compare_versions(*pairs: tuple[str | None, str | None]) -> EvidenceApplicability:
    """Known mismatch wins; missing values never establish equality."""
    if any(actual and target and actual != target for actual, target in pairs):
        return EvidenceApplicability.NOT_APPLICABLE
    if any(not actual or not target for actual, target in pairs):
        return EvidenceApplicability.UNKNOWN
    return EvidenceApplicability.APPLICABLE


def same_config_snapshot(left: EvidenceRecord, right: EvidenceRecord) -> bool:
    """Test source identity only. Different snapshots need not be incompatible."""
    return (
        left.case_id == right.case_id
        and left.observation_id == right.observation_id
        and left.source_config_digest is not None
        and left.source_config_digest == right.source_config_digest
    )
