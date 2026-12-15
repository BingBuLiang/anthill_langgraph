"""Message disclosure checks shared by projection, transport and recall."""

from anthill.host.decision_sources import source_is_current
from anthill.host.history import visible_message


def project_message(tx, case_id, message, pin, resolve):
    """Apply the same disclosure check on first send, transport validation and recall."""
    basis = {}
    if "reviews" in message:
        basis = tx.message(case_id, message["message_id"], include_basis=True)["claim_basis"]

    def citation(ref):
        if ref.startswith("claim:"):
            proof = basis.get(ref)
            if not proof or any(not source_is_current(tx, case_id, source) for source in proof["evidence"]):
                return None
        return resolve(tx, case_id, message["sender"], ref)

    return visible_message(message, pin, citation=citation)
