"""Derive GDA coverage feedback from submitted Results and current Case records."""

from re import fullmatch

from anthill.contracts.references import ReferenceIssue
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.result_proposals import SaveDiagnosis, result_field

RESULT_WRITE_EVENTS = frozenset({"propose_result", "save_diagnosis"})


def result_feedback(log, actor):
    """Only a later SDK receipt can acknowledge a successful submission, including reuse."""
    saved, pending = {}, {}
    for row in log:
        if row.get("actor") != actor:
            continue
        if row["kind"] == "result_proposed":
            saved[row["ref"]] = pending[row["ref"]] = row
        elif row["kind"] == "action" and row["name"] in RESULT_WRITE_EVENTS and row["outcome"] == "EXECUTED":
            ref = row["result"]
            # Reusing an identical submission also makes it the latest one.
            saved[ref] = saved.pop(ref)
            pending[ref] = saved[ref]
        elif row["kind"] == "material_delivered":
            for ref in row["refs"]:
                pending.pop(ref, None)
    return saved, list(pending.values())


def saved_result_coverage(tx, case_id, actor, reference):
    """Summarize only explicit symptom explanations, not diagnostic completeness."""
    case = tx.get(case_id)
    log = tx.diagnosis_events(case_id)
    rows, _ = result_feedback(log, actor)
    state = EpistemicState.from_events(case_id, log)

    def symptoms(row):
        action = row["proposal"]
        if pin := action.get("hypothesis"):
            key, _, version = pin.rpartition("@")
            current = state.hypothesis(key)
            if current is None or str(current.version) != version:
                return set()
        return {item["symptom"] for item in action.get("explained_symptoms", ())}

    selected = symptoms(rows[reference])
    covered = {item for row in rows.values() for item in symptoms(row)}
    missing = sorted({symptom.symptom_id for symptom in case.task.goal.symptoms} - covered)
    return {
        "explained_symptoms": sorted(selected), "unexplained_symptoms": missing,
        "guidance": (
            "Continue investigating remaining symptoms, or save an explicit partial diagnosis."
            if missing else "Review saved Results and finish when your investigation is complete."
        ) + " FINISH revalidates the selected Results and their sources.",
    }


def submit_result(tx, case_id, actor, action: SaveDiagnosis, *, snapshot, check_output, propose_result):
    try:
        return propose_result(
            tx, case_id, actor, action.terminal(), check_output=check_output,
            topology_basis=lambda _: snapshot(tx, case_id)[1].citation_basis(),
        )
    except ReferenceIssue as error:
        error.field = result_field(error.field, action)
        raise


def finish_result_field(tx, case_id, actor, args, error):
    refs = args.get("references", ())
    ref = error.details.get("result_ref") or (refs[0] if len(refs) == 1 else None)
    saved = tx.saved_result(case_id, ref) if ref else None
    proposal = saved["proposal"] if saved and saved["actor"] == actor else None
    return result_field(error.field, proposal)


def diagnosis_validation(args, feedback):
    if (args.get("kind", "CONCLUDE") == "CONCLUDE"
            and "locations" not in args and not any(d.get("field_path") == "locations"
                                                     for d in feedback["detail"])):
        feedback["detail"] = [{
            "field_path": "locations", "error_type": "missing",
            "message": "Provide a fault location with supporting sources.",
            "next_step": "Add at least one fault location in locations. No Result was saved.",
        }, *feedback["detail"]]


def finish_validation(feedback, error):
    first = error.detail[0]
    if all(
        str(item["field_path"]).split("[")[0] == "results"
        and item["error_type"] in {"missing", "too_short", "string_pattern_mismatch"}
        for item in error.detail
    ):
        feedback["reason_code"] = "FINISH_PROPOSAL_REQUIRED"
        guidance = "Select at least one Result saved by save_diagnosis in finish.results."
        feedback["detail"] = [{
            "code": feedback["reason_code"], "field_path": first["field_path"],
            "message": guidance, "next_step": guidance, "repair": "FINISH",
        }]


def result_reference(tx, case_id, actor, name, args, error):
    field = finish_result_field(tx, case_id, actor, args, error) if name == "finish" else error.field
    return {
        "stage": "REFERENCE_VALIDATION", "code": error.code, "field_path": field[:160],
        "message": str(error.details.get("message", error.guidance))[:1200],
        "next_step": error.guidance[:1200],
        "repair": error.details.get("repair", "FINISH" if name == "finish" else "Result"),
        **{key: error.details[key] for key in ("result_ref", "unexplained_symptoms")
           if key in error.details},
    }


def result_rejection(feedback):
    errors = []
    for issue in feedback.get("detail") or ({"field_path": "$"},):
        item = {
            "field": issue["field_path"], "code": issue.get("code") or feedback["reason_code"],
            "guidance": (issue.get("message") if feedback["reason_code"] == "CTBENCH_ANSWER_FIELDS" else None)
            or issue.get("next_step") or issue.get("message") or feedback.get("guidance")
            or "Review the available Results and correct the input before retrying.",
        }
        if issue.get("result_ref"):
            item["result"] = issue["result_ref"]
        if issue.get("unexplained_symptoms"):
            item["unexplained_symptoms"] = issue["unexplained_symptoms"]
        errors.append(item)
    feedback["result"] = {"status": "REJECTED", "errors": errors}


def reject_result(error, field, result_ref, action, current, delivered, report_guidance):
    code = str(error).partition(":")[0]
    message = str(error)
    if isinstance(error, ReferenceIssue):
        code, field, message = error.code, error.field, error.guidance
    if not fullmatch(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+", code):
        code = "RESULT_ADMISSION_DENIED"
    kind, _, problem = code.partition("_")
    repair = "Result"
    guidance = "Correct this Result field with save_diagnosis and select the saved Result in FINISH."
    if code == "CLAIM_SOURCE_NOT_DELIVERED":
        repair = "reasoning"
        guidance = "Check the Claim grounding or submit a different lawful basis with save_diagnosis."
    elif code == "DIAGNOSIS_BASIS_NOT_DELIVERED":
        message = "The cited evidence was not delivered to the current GDA."
        guidance = (
            "Obtain authorized delivery or submit a corrected save_diagnosis with a delivered basis. "
            "Repeating FINISH or editing finish.results alone cannot repair this Result."
        )
    elif code == "CTBENCH_ANSWER_FIELDS":
        guidance = "Correct the output selection with save_diagnosis. Changing finish.note cannot change it."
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
            "Use a current delivered hypothesis reference returned by record_hypotheses or "
            "revise_hypothesis. Do not construct a reference from a mechanism description."
        )
    elif code.startswith(("HYPOTHESIS_", "CLAIM_", "RCA_REPORT_", "RCA_INDEPENDENT_",
                          "RCA_STRUCTURE_", "RCA_CONTESTED_", "RCA_DECISIVE_")):
        repair = "reasoning"
        guidance = (
            "Review current versions, evidence, independent REPORTs and objections. "
            "Resolve the indicated issue before resubmitting with save_diagnosis or select a valid Result."
        )
    raise ReferenceIssue(
        kind, problem, field, "", guidance=guidance,
        details={"message": message, "repair": repair, **({"result_ref": result_ref} if result_ref else {})},
    )
