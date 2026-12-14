"""Derive GDA coverage feedback from submitted Results and current Case records."""

from anthill.host.history import delivered_messages, material_delivered
from anthill.host.report_authority import current_reports, formal_reports
from anthill.reasoning.graph import EpistemicState
from anthill.topology.versions import topology_version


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


def public_locations(action):
    rows = []
    for index, item in enumerate(action.get("locations", ())):
        row = dict(item)
        row["sources"] = row.pop("references", [])
        outputs = [{k: v for k, v in value.items() if k != "location_index" and v is not None}
                   for value in action.get("output_selections", ()) if value["location_index"] == index]
        if outputs:
            row["outputs"] = outputs
        rows.append(row)
    return rows


def diagnosis_context(tx, case, actor, structure, *, graph_pins):
    """Show saved Results and pending coverage feedback to their author."""
    case_id = case.case_id
    log = tx.diagnosis_events(case_id)
    state = EpistemicState.from_events(case_id, log)
    delivered = material_delivered(tx, case_id, actor)
    candidates = {}
    for ref in state.hypothesis_refs:
        row = state.hypothesis(ref)
        pin = f"{ref}@{row.version}"
        if (row.producer.instance_handle != actor and pin not in delivered
                or not all(case.task.allows_fault_target(device) for device in row.fault_targets)):
            continue
        candidates[pin] = {
            "version_ref": pin, "fault_targets": list(row.fault_targets), "reports": [],
            **({"mechanism": row.mechanism} if pin not in graph_pins else {}),
        }

    if candidates:
        confirmed = dict(delivered_messages(tx, case_id, actor))
        active = current_reports(
            tx, case_id, actor, state,
            topology_version=lambda ref: topology_version(structure[ref]) if ref in structure else None,
        )
        for message in formal_reports(tx, case_id):
            mid = message["message_id"]
            for item in message["reviews"]:
                target = item["target_ref"]
                if target in candidates and target in confirmed.get(mid, ()):
                    candidates[target]["reports"].append({
                        "message_id": mid, "coverage": item["coverage"], "verdict": item["verdict"],
                        "applicable": (mid, target) in active,
                    })

    saved, pending = result_feedback(log, actor)
    current = next(reversed(saved.values()), {})
    submitted = [{
        "result_ref": row["ref"], "kind": row["proposal"]["kind"],
        "hypotheses": list(_selected(row["proposal"], candidates)),
        "reports": row["proposal"].get("reports", []),
        "limitations": row["proposal"].get("limitations", []),
        "unresolved": row["proposal"].get("unresolved", []),
    } for row in saved.values()]
    selected_pins = {pin for item in submitted for pin in item["hypotheses"]}
    notices = []
    for row in pending:
        action = row["proposal"]
        selected = _selected(action, candidates)
        notices.append({
            "result_ref": row["ref"],
            "kind": action["kind"],
            **({"hypothesis": action["hypothesis"], "locations": public_locations(action)}
               if action["kind"] == "CONCLUDE" and selected else {"hypotheses": selected}),
            "not_selected": [pin for pin in candidates if pin not in selected_pins],
            "open_requests": [ref for ref, (sender, _) in tx.relations(case_id).items() if sender == actor],
            "guidance": "Select saved Results in FINISH, continue investigation or submit a revision.",
        })

    selected = _selected(current.get("proposal", {}), candidates)
    for pin, item in candidates.items():
        item["in_current_result"] = pin in selected

    return {
        "diagnostic_hypotheses": list(candidates.values()),
        "current_result_ref": current.get("ref"),
        **({"submitted_results": submitted} if submitted else {}),
        **({"diagnostic_coverage": notices} if notices else {}),
    }


def _selected(proposal, candidates):
    # A saved Result can become stale. Show only its current candidate links.
    pins = [proposal["hypothesis"]] if proposal.get("kind") == "CONCLUDE" else proposal.get("hypotheses", ())
    return [pin for pin in pins if pin in candidates]
