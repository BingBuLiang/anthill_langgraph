"""Role-authorized message and report delivery shared by both runtimes."""
from anthill.contracts.errors import DomainError, PermissionDenied
from anthill.evidence.sources import evidence_source
from anthill.host.history import VERIFIER
from anthill.topology.versions import topology_id

def visible_message(message, resolve):
    """Filter exact pins and withhold associated text when its disclosure cannot be proven."""
    def allowed(ref):
        try:
            return resolve(ref) == ref
        except PermissionDenied:
            return False

    visible = dict(message)
    for field in ("references", "targets"):
        if field in message:
            visible[field] = [pin for pin in message[field] if allowed(pin)]
            if len(visible[field]) != len(message[field]):
                visible[field + "_withheld"] = True
                visible["body_withheld"] = True
    if message.get("hypothesis") and not allowed(message["hypothesis"]):
        visible.pop("hypothesis")
        visible["body_withheld"] = True
    if visible.get("body_withheld"):
        for field in ("reason", "instruction", "note", "coverage", "verdict"):
            visible.pop(field, None)
    return visible


def system_view(tx, case_id, event, *, authorize=None):
    """Keep execution failures in the audit. Only live notices offer a new delegation."""
    if event.get("kind") != "closed" or event.get("outcome") != "FAILED":
        return event
    target = tx.instances(case_id)[event["actor"]]
    if target["capability"] != VERIFIER:
        return event
    notice = {
        "kind": "closed", "request_id": event["request_id"], "outcome": "FAILED",
        "reason_code": "VERIFICATION_UNAVAILABLE",
        "guidance": "Independent verification did not complete. No REPORT was produced. "
                    "The hypothesis remains unverified by this request.",
    }
    if authorize is not None:
        # A fresh request may create a verifier after the previous one terminated.
        caller = tx.message(case_id, event["request_id"])["sender"]
        notice["can_request_again"] = (
            tx.instances(case_id)[caller]["status"] != "DONE"
            and authorize(tx, case_id, caller, "request", VERIFIER)
        )
    return notice


def message_view(message):
    """Only message reference fields contain Host topology pins."""
    return {**message, **{
        field: [topology_id(ref) for ref in message[field]]
        for field in ("references", "targets") if field in message
    }}


def project_message(tx, case_id, message, pin, resolve):
    if not message.get("verdict"):
        return visible_message(message, pin)
    basis = tx.message(case_id, message["message_id"], include_basis=True)["claim_basis"]

    def citation(ref):
        if ref.startswith("claim:"):
            proof = basis.get(ref)
            if not proof:
                return None
            try:
                for source in proof["evidence"]:
                    evidence_source(tx, case_id, source)
            except DomainError:
                return None
            if resolve(tx, case_id, message["sender"], ref) != ref:
                return None
        return pin(ref)

    return visible_message(message, citation)
