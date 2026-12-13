"""Sanitize evidence access errors before returning feedback."""

from anthill.evidence.references import ReferenceIssue
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.exceptions import BudgetExceeded
from anthill.network.errors import UnsupportedCapability

_ACCESS_ERRORS = (BudgetExceeded, PermissionDenied, ContractViolation, UnsupportedCapability)


def _access_code(exc: Exception) -> str:
    # Only fixed/typed reason codes leave the Host. Never echo output or search terms.
    if isinstance(exc, ReferenceIssue):
        return exc.code
    reason = str(exc)
    if reason.isascii() and reason.replace("_", "").isalnum() and len(reason) <= 96:
        return reason
    if isinstance(exc, PermissionDenied):
        return "EVIDENCE_ACCESS_DENIED"
    if isinstance(exc, BudgetExceeded):
        return "EVIDENCE_ACCESS_BUDGET"
    return "EVIDENCE_ACCESS_REJECTED"
