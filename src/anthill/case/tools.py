"""Derive GDA coverage feedback from submitted Results and current Case records."""

from dataclasses import dataclass
from re import fullmatch

from pydantic import ValidationError

from anthill.contracts.errors import DomainError
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.raw_outputs import RawOutputError
from anthill.reasoning.result_proposals import SaveDiagnosis, result_field

RESULT_WRITE_EVENTS = frozenset({"propose_result", "save_diagnosis"})


@dataclass(frozen=True)
class DiagnosisCapability:
    tx: object
    case_id: str
    actor: str
    snapshot: object
    check_output: object
    propose_result: object

    def save(self, action):
        existing = {event["ref"] for event in self.tx.diagnosis_events(self.case_id)
                    if event["kind"] == "result_proposed" and event["actor"] == self.actor}
        with self.tx.savepoint():
            ref = submit_result(
                self.tx, self.case_id, self.actor, action, snapshot=self.snapshot,
                check_output=self.check_output, propose_result=self.propose_result,
            )
        if ref in existing:
            return {"status": "UNCHANGED", "result_ref": ref, "message": "Already saved. No need to resubmit."}
        return {"status": "SAVED", "result_ref": ref,
                "message": f"Saved Results: {len(existing) + 1}. Continue investigating open issues."}


class SaveDiagnosisTool:
    name = "save_diagnosis"
    input_model = SaveDiagnosis
    description = (
        "Save each verified cause promptly. Earlier saves remain intact. Continue investigating. "
        "Use only fields for the chosen kind. "
        "Replace example IDs with actual references.\n"
        "CONCLUDE: requires full independent support, hypothesis, summary and at least one location. "
        "Cite sources inside each location. Omit reports only when support is unique.\n"
        '{"kind":"CONCLUDE","hypothesis":"H1@1","summary":"A missing return route on R1 prevents DNS replies from reaching the client.",'
        '"locations":[{"device":"R1","object":"Return route to 192.0.2.0/24","fault_kind":"MISSING","sources":["E1"]}]}\n'
        "PARTIAL: provide summary, at least one unresolved question and at least one supporting "
        "reference in top-level sources or reports.\n"
        '{"kind":"PARTIAL","summary":"DNS queries reach the server.","sources":["E2"],'
        '"unresolved":["Where are the replies lost?"]}\n'
        "ABSTAIN: provide reason when no finding can be supported. Optionally list unresolved questions.\n"
        '{"kind":"ABSTAIN","reason":"No available observation identifies the affected traffic."}'
    )
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        try:
            action = self.input_model.model_validate(arguments)
            return context.save(action)
        except ValidationError as error:
            def path(loc):
                result = ""
                for item in loc:
                    result += f"[{item}]" if isinstance(item, int) else ("." if result else "") + item
                return result or "$"
            return {"status": "FAILED", "errors": [
                {"path": path(issue["loc"]) if issue["loc"] else issue.get("ctx", {}).get("field", "$"),
                 "message": issue["msg"]}
                for issue in error.errors()
            ]}
        except ReferenceIssue as error:
            if error.code == "CTBENCH_ANSWER_FIELDS" and error.details.get("output_errors"):
                return {"status": "FAILED", "errors": error.details["output_errors"]}
            return {"status": "FAILED", "errors": [{"path": error.field, "message": error.guidance,
                     **({"current_ref": error.details["current_ref"]} if "current_ref" in error.details else {}),
                     **({"refs": [row["source"] for row in error.details.get("conflicts", ()) if row.get("source")]}
                        if any(row.get("source") for row in error.details.get("conflicts", ())) else {})}]}
        except RawOutputError:
            raise
        except DomainError as error:
            if str(error).startswith("EVIDENCE_ARCHIVE_INTEGRITY"):
                raise
            return {"status": "FAILED", "errors": [{"path": "$", "message": str(error)}]}


def saved_action_ref(row):
    """Read a successful save from either feedback or historical action records."""
    if row.get("name") not in RESULT_WRITE_EVENTS:
        return None
    feedback = row.get("feedback")
    if isinstance(feedback, dict):
        if row.get("outcome") == "EXECUTED" and feedback.get("status") in {"SAVED", "UNCHANGED"}:
            return feedback.get("result_ref")
        return None
    if row.get("status") in {"SAVED", "UNCHANGED"}:
        return row.get("result_ref") or row.get("result")
    if row.get("outcome") == "EXECUTED":
        return row.get("result")
    return None


def result_feedback(log, actor):
    """Only a later SDK receipt can acknowledge a successful submission, including reuse."""
    saved, pending = {}, {}
    for row in log:
        if row.get("actor") != actor:
            continue
        if row["kind"] == "result_proposed":
            saved[row["ref"]] = pending[row["ref"]] = row
        elif row["kind"] == "action" and (ref := saved_action_ref(row)) in saved:
            # Reusing an identical submission also makes it the latest one.
            saved[ref] = saved.pop(ref)
            pending[ref] = saved[ref]
        elif row["kind"] == "material_delivered":
            for ref in row["refs"]:
                pending.pop(ref, None)
    return saved, list(pending.values())


def submit_result(tx, case_id, actor, action: SaveDiagnosis, *, snapshot, check_output, propose_result):
    try:
        return propose_result(
            tx, case_id, actor, action.terminal(), check_output=check_output,
            topology_basis=lambda _: snapshot(tx, case_id)[1].citation_basis(),
        )
    except ReferenceIssue as error:
        if error.code == "CTBENCH_ANSWER_FIELDS":
            if error.field == "output_selections":
                targets = ", ".join(f"locations[{i}].outputs ({loc.device})" for i, loc in enumerate(action.locations))
                error.guidance += f" Available output fields: {targets}."
            else:
                proposal = action.model_dump(exclude_unset=True)
                for issue in error.details.get("output_errors", ()):
                    issue["path"] = result_field(issue["path"], proposal)
        error.field = result_field(error.field, action)
        raise


_PARTIAL_BASIS = (
    "In sources, cite Evidence excerpts you have read or exact delivered grounded Claim versions. "
    "In reports, cite delivered reports with substantive evidence. No Result was saved."
)


def public_result_issue(issue, actor):
    """Project ownership without changing the recorded conflict or inferring a missing role."""
    if "conflicts" not in issue:
        return issue
    rows = []
    for conflict in issue["conflicts"]:
        row = conflict.copy()
        if "owner" in row:
            row["owned_by_you"] = row.pop("owner") == actor
        rows.append(row)
    return {**issue, "conflicts": rows}


def reject_result(error, field, result_ref, action, current, delivered, report_guidance):
    code = str(error).partition(":")[0]
    message = str(error)
    if isinstance(error, ReferenceIssue):
        code, field, message = error.code, error.field, error.guidance
    if not fullmatch(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+", code):
        code = "RESULT_ADMISSION_DENIED"
    kind, _, problem = code.partition("_")
    repair = "Result"
    guidance = "Correct this Result field with save_diagnosis and select the saved Result in finish_diagnosis."
    if code == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED":
        message = guidance = _PARTIAL_BASIS
    elif code == "CLAIM_SOURCE_NOT_DELIVERED":
        repair = "reasoning"
        guidance = "Check the Claim grounding or submit a different lawful basis with save_diagnosis."
    elif code == "DIAGNOSIS_BASIS_NOT_DELIVERED":
        message = "This Evidence ID is unavailable for this citation."
        guidance = (
            "Correct the source in save_diagnosis. "
            "Use a valid Evidence ID or a delivered grounded Claim version."
        )
    elif code == "CTBENCH_ANSWER_FIELDS":
        guidance = message
        if result_ref is not None:
            guidance += " Correct the output with save_diagnosis. Changing finish_diagnosis.note cannot change it."
    elif result_ref is None and action.kind == "CONCLUDE" and code in {
        "RCA_REPORT_TARGET_MISMATCH", "RCA_REPORT_NOT_CITED_OR_DELIVERED",
        "RCA_INDEPENDENT_HVA_REPORT_REQUIRED",
    }:
        repair = "reasoning"
        guidance = report_guidance(action.hypothesis, current, delivered)
    elif code in {"HYPOTHESIS_NOT_FOUND", "HYPOTHESIS_WRONG_TYPE",
                  "HYPOTHESIS_VERSION_NOT_CURRENT_OR_DELIVERED"}:
        repair = "reasoning"
        guidance = (
            "Use a current delivered hypothesis reference returned by update_hypothesis. "
            "Do not construct a reference from a mechanism description."
        )
    elif code.startswith(("HYPOTHESIS_", "CLAIM_", "RCA_REPORT_", "RCA_INDEPENDENT_",
                          "RCA_STRUCTURE_", "RCA_CONTESTED_", "RCA_DECISIVE_")):
        repair = "reasoning"
        guidance = (
            "Review current versions, evidence, independent REPORTs and objections. "
            "Resolve the indicated issue before resubmitting with save_diagnosis or select a valid Result."
        )
    details = {}
    if isinstance(error, ReferenceIssue):
        details.update(error.details)
        if code == "DIAGNOSIS_BASIS_NOT_DELIVERED":
            details["referenceable"] = False
        if error.ref and error.ref != details.get("target"):
            details["reference"] = error.ref
        if code in {"FAULT_LOCATION_DEVICE_REQUIRED", "FAULT_LOCATION_DEVICE_MISMATCH",
                    "FAULT_LOCATION_WRONG_SOURCE", "RCA_CONTESTED_MECHANISM", "EVIDENCE_CONTENT_REQUIRED",
                    "RCA_DUPLICATE_REPORT_REFERENCE", "RCA_INVALID_REPORT_SELECTION",
                    "RCA_LOCATION_OUTSIDE_MECHANISM_FAULT_TARGETS", "RCA_INVALID_SYMPTOM"}:
            guidance = error.guidance
    if code == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED":
        details.update(target=action.hypothesis, required="Delivered FULL_MECHANISM SUPPORTED HVA REPORT")
    raise ReferenceIssue(
        kind, problem, field, "", guidance=guidance,
        details={**details, "message": message, "repair": repair, **({"result_ref": result_ref} if result_ref else {})},
    )
