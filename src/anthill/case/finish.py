"""Diagnosis-specific terminal selection, readiness and feedback."""

from re import fullmatch

from anthill.case.ledger import coverage_pending
from anthill.case.result import DiagnosisResult, check_selection, merge_source
from anthill.contracts.errors import DomainError
from anthill.contracts.references import ReferenceIssue
from anthill.host.history import SCOPING
from anthill.host.instances import ROOT_TASK
from anthill.reasoning.result_proposals import Finish


def finish_references(arguments):
    return Finish.model_validate(arguments, strict=True)


def outstanding_work(tx, case_id, actor, instances):
    """Require review of open collaboration and unfinished task work."""
    related = {key for key, row in instances.items() if row["task_id"] == ROOT_TASK}
    for rid, (caller, callee) in tx.relations(case_id).items():
        if caller in related or callee in related:
            return f"Request {rid} is still open. Await its report or cancel it if obsolete."
    for _, event in tx.pending(case_id, actor):
        if event["kind"] == "feature_discovered":
            return f"Review the new features on {event['device']} before finishing."
        if event["kind"] == "closed":
            return f"Review the outcome of {event['request_id']} before finishing."
        if event.get("message_id"):
            message = tx.message(case_id, event["message_id"])
            if message["primitive"] in {"INFORM", "REPORT", "HANDOFF"}:
                return f"Review the incoming {message['primitive']} before finishing."
    for key, row in instances.items():
        turn = row["turn"]
        if key == actor or not turn or row["status"] == "DONE":
            continue
        if key not in related and not (row["task_id"] is None and row["capability"] == SCOPING):
            continue
        _, reply, _ = tx.turn(case_id, turn)
        if reply is None or len(tx.actions(case_id, turn)) < len(reply["tool_calls"]):
            return "Investigation is still in progress. Await and review its findings."


def select_results(tx, case, actor, result_ids, *, bind, revalidate, topology_basis,
                   reason=None, unresolved=(), recovery_exclusions=None):
    """Explicit selections fail closed. Host recovery isolates invalid rows, newest first."""
    case_id = case.case_id
    task_id = tx.instances(case_id)[actor]["task_id"]
    results, sources, seen = [], {}, set()
    for index, ref in enumerate(result_ids):
        if ref in seen:
            continue
        seen.add(ref)
        candidate = tx.saved_result(case_id, ref) if fullmatch(r"R[1-9][0-9]*", ref) else None
        if (candidate is None or candidate["actor"] != actor
                or candidate["task_id"] != task_id or candidate["ref"] != ref):
            raise ReferenceIssue(
                "FINISH", "PROPOSAL_REQUIRED", f"references[{index}]", ref,
                guidance="Use only your saved Result IDs in finish_diagnosis.results.",
            )
        try:
            result, bindings = revalidate(
                candidate, bind, index, tx=tx, case=case, actor=actor, topology_basis=topology_basis,
            )
        except DomainError as error:
            if recovery_exclusions is None:
                raise
            recovery_exclusions[ref] = str(error)
            continue
        if recovery_exclusions is not None and any(
            result.mechanisms.keys() & row.mechanisms.keys() for row in results
        ):
            recovery_exclusions[ref] = "SUPERSEDED_BY_LATER_RESULT"
            continue
        results.append(result)
        for key, source in bindings.items():
            sources[key] = merge_source(sources.get(key), source)
    if recovery_exclusions is not None:
        if not results:
            return None
        results.reverse()  # Host considers the latest valid revision of each RCA first.
    elif reason or unresolved or any(row.decision == "PARTIAL" for row in results):
        if not reason or not (unresolved or any(row.unresolved for row in results)) or any(
            row.decision == "ABSTAIN" for row in results
        ):
            raise ReferenceIssue("FINISH", "PARTIAL_JUSTIFICATION_REQUIRED", "reason", "",
                                 guidance="Explain why work cannot continue and list unresolved issues. "
                                          "Do not combine PARTIAL with ABSTAIN.")
    elif not results:
        raise ReferenceIssue("FINISH", "PROPOSAL_REQUIRED", "references", "",
                             guidance="Select at least one Result saved by save_diagnosis.")
    check_selection(results, case.task)
    return DiagnosisResult(case_id=case_id, case_revision=case.revision + 1, results=tuple(results),
                           source_bindings=sources, partial_reason=reason, unresolved=tuple(unresolved))


def readiness(tx, case_id, actor, instances, journal, allow_text, *, complete_coverage):
    """Judge collaboration and ledger facts before committing a diagnosis."""
    if work := outstanding_work(tx, case_id, actor, instances):
        return {"outcome": "REJECTED", "reason_code": "INVESTIGATION_PENDING", "guidance": work}
    rows, gap = complete_coverage(tx, case_id, actor, instances, journal, allow_text)
    if rows is None:
        return {"outcome": "REJECTED", "reason_code": "INVESTIGATION_PENDING", "guidance": gap}
    if pending := coverage_pending(rows):
        return {"outcome": "REJECTED", "reason_code": "COVERAGE_INCOMPLETE",
                "guidance": "Review the pending investigation responsibilities before finishing.",
                "pending": pending}
    if gap:
        return {"outcome": "REJECTED", "reason_code": "COVERAGE_INCOMPLETE", "guidance": gap}
    return None


def reference_feedback(error):
    """Expose terminal selection errors using the public input field names."""
    path = error.field.replace("references", "results", 1) if error.field.startswith("references") else error.field
    message = error.guidance
    if error.details.get("unexplained_symptoms"):
        message += " Unexplained symptoms: " + ", ".join(error.details["unexplained_symptoms"]) + "."
    return path, message
