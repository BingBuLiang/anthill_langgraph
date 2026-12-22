"""Derive GDA coverage feedback from submitted Results and current Case records."""

from re import fullmatch

from anthill.contracts.references import ReferenceIssue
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


def saved_result_coverage(case, reference, rows, valid, candidates, requests, devices, reads):
    """Describe the save-time snapshot. Reading a device makes no causal assertion."""
    saved, selected, covered = [], set(), set()
    for ref, row in rows.items():
        action = row["proposal"]
        pin = action.get("hypothesis")
        saved.append({
            "result_ref": ref, "kind": action["kind"], "valid": ref in valid,
            "summary": (action.get("summary") or action.get("reason") or "")[:240],
            **({"hypothesis": pin, "reports": action["reports"]} if pin else {}),
        })
        if ref in valid and pin:
            selected.add(pin)
            covered.update(item["symptom"] for item in action["explained_symptoms"])
    action = rows[reference]["proposal"]
    symptoms = {item.symptom_id for item in case.task.goal.symptoms}
    return {
        "result": reference, "saved_results": saved,
        "explained_symptoms": sorted(item["symptom"] for item in action.get("explained_symptoms", ())),
        "unexplained_symptoms": sorted(symptoms - covered),
        "diagnostic_progress": {
            "known_devices": sorted(devices), "read_devices": sorted(reads),
            "unread_devices": sorted(devices - reads.keys()),
            "commands": {device: sorted(commands) for device, commands in reads.items()},
            "open_hypotheses": sorted(candidates.keys() - selected),
            "reviews": {pin: item["reports"] for pin, item in candidates.items() if item["reports"]},
            "pending_requests": requests,
        },
        "checks": {
            "result_admitted": True,
            "task_output_valid": True if action["kind"] == "CONCLUDE" and case.task.output_spec
            and case.task.output_spec.adapter_options else None,
        },
        "guidance": "Explained symptoms may have additional independent causes. Device reads show "
                    "observation availability. Assess each relevant device's causal role separately. "
                    "Hypotheses and reviews cover only identified mechanisms. Empty lists do not "
                    "establish that all causes have been found. Before finishing, review unexplained "
                    "anomalies and consider whether service would recover if all confirmed faults "
                    "were absent. Investigate gaps that could change the diagnosis or preserve material "
                    "uncertainty in a partial result. Use finish_diagnosis in a later turn when "
                    "justified. Selected Results and sources will be revalidated.",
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


_PARTIAL_BASIS = (
    "In sources, cite Evidence excerpts you have read or exact delivered grounded Claim versions. "
    "In reports, you may map exact current hypothesis versions to delivered reports with "
    "substantive evidence. No Result was saved."
)


def diagnosis_validation(args, feedback):
    kind = args.get("kind", "CONCLUDE")
    detail = list(feedback["detail"])
    for key in SaveDiagnosis.required_fields(kind):
        if not args.get(key) and not any(row["field_path"] == key for row in detail):
            detail.append({
                "field_path": key, "error_type": "missing",
                "message": f"Supply {key} for {kind}. No Result was saved.",
            })
    if kind == "PARTIAL" and not args.get("sources") and not args.get("reports"):
        detail.append({
            "field_path": "sources", "error_type": "missing_basis",
            "message": _PARTIAL_BASIS,
        })
    feedback["detail"] = detail


def finish_validation(feedback, error):
    first = error.detail[0]
    if all(
        str(item["field_path"]).split("[")[0] == "results"
        and item["error_type"] in {"missing", "too_short", "string_pattern_mismatch"}
        for item in error.detail
    ):
        feedback["reason_code"] = "FINISH_PROPOSAL_REQUIRED"
        guidance = "Select at least one Result saved by save_diagnosis in finish_diagnosis.results."
        feedback["detail"] = [{
            "code": feedback["reason_code"], "field_path": first["field_path"],
            "message": guidance, "next_step": guidance, "repair": "FINISH",
        }]


_RESULT_DETAILS = ("target", "conflicts", "report_targets", "reference", "current_ref", "required", "referenceable")


def result_reference(tx, case_id, actor, name, args, error):
    field = finish_result_field(tx, case_id, actor, args, error) if name == "finish_diagnosis" else error.field
    return {
        **({"reference": error.ref} if error.ref else {}),
        "stage": "REFERENCE_VALIDATION", "code": error.code, "field_path": field[:160],
        "message": str(error.details.get("message", error.guidance))[:1200],
        "next_step": error.guidance[:1200],
        "repair": error.details.get("repair", "FINISH" if name == "finish_diagnosis" else "Result"),
        **{key: error.details[key] for key in ("result_ref", "unexplained_symptoms", *_RESULT_DETAILS)
           if key in error.details},
    }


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
        item.update({k: issue[k] for k in _RESULT_DETAILS if k in issue})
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
        guidance = "Correct the output selection with save_diagnosis. Changing finish_diagnosis.note cannot change it."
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
    details = {}
    if isinstance(error, ReferenceIssue):
        details.update(error.details)
        if code == "DIAGNOSIS_BASIS_NOT_DELIVERED":
            details["referenceable"] = False
        if error.ref and error.ref != details.get("target"):
            details["reference"] = error.ref
        if code in {"RCA_CONTESTED_MECHANISM", "EVIDENCE_CONTENT_REQUIRED",
                    "RCA_DUPLICATE_REPORT_REFERENCE", "RCA_INVALID_REPORT_SELECTION",
                    "RCA_LOCATION_OUTSIDE_MECHANISM_FAULT_TARGETS", "RCA_INVALID_SYMPTOM"}:
            guidance = error.guidance
    if code == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED":
        details.update(target=action.hypothesis, required="Delivered FULL_MECHANISM SUPPORTED HVA REPORT")
    raise ReferenceIssue(
        kind, problem, field, "", guidance=guidance,
        details={**details, "message": message, "repair": repair, **({"result_ref": result_ref} if result_ref else {})},
    )
