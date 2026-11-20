"""Scope and version checks for evidence reuse."""

from enum import StrEnum

from anthill.contracts.evidence import EvaluationContext, EvidenceRecord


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
    """Require matching known epochs and semantic versions for this exact subject.

    A supplied target timestamp denotes a single instant. Epochs do not imply a
    validity window. The caller should supply active candidates from the ledger.
    """
    if record.case_id != case_id or record.subject_key != subject_key:
        return EvidenceApplicability.NOT_APPLICABLE
    if evaluation.target_time is not None and record.version.observed_at != evaluation.target_time:
        return EvidenceApplicability.NOT_APPLICABLE
    if parser_version is not None and record.parser_version != parser_version:
        return EvidenceApplicability.NOT_APPLICABLE

    return _compare_versions(
        (record.version.config_epoch, evaluation.config_epoch),
        (record.version.state_epoch, evaluation.state_epoch),
        (record.semantic_model_version, evaluation.checker_model_version),
    )


def assess_joint_applicability(
    left: EvidenceRecord, right: EvidenceRecord
) -> EvidenceApplicability:
    """Check whether two same-subject facts can be compared in one time slice."""
    if (
        left.case_id != right.case_id
        or left.subject_key != right.subject_key
        or left.version.observed_at != right.version.observed_at
        or left.parser_version != right.parser_version
    ):
        return EvidenceApplicability.NOT_APPLICABLE

    return _compare_versions(
        (left.version.config_epoch, right.version.config_epoch),
        (left.version.state_epoch, right.version.state_epoch),
        (left.semantic_model_version, right.semantic_model_version),
    )


def _compare_versions(*pairs: tuple[str | None, str | None]) -> EvidenceApplicability:
    if any(actual and target and actual != target for actual, target in pairs):
        return EvidenceApplicability.NOT_APPLICABLE
    if any(not actual or not target for actual, target in pairs):
        return EvidenceApplicability.UNKNOWN
    return EvidenceApplicability.APPLICABLE
