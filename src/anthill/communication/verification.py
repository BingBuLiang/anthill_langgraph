from typing import Annotated

from pydantic import StringConstraints

from anthill.contracts.base import Ref, StrictModel


class VerificationReferenceIssue(StrictModel):
    """Host feedback for a rejected reference, separate from claim truth."""

    field: Ref
    code: Ref
    invalid_refs: tuple[Ref, ...]
    retryable: bool = True
    reference_source: Ref


MAX_REPORT_RATIONALE_LENGTH = 4096
ReportRationale = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_REPORT_RATIONALE_LENGTH, pattern=r"\S"),
]
