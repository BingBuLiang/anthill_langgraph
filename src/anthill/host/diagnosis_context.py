"""Derive GDA coverage feedback from submitted Results and current Case records."""

from anthill.host.history import material_delivered
from anthill.host.report_authority import current_evaluations, evaluation_delivered, evaluations
from anthill.reasoning.graph import EpistemicState
from anthill.topology.versions import topology_version


def result_feedback(log, actor):
    """Only a later SDK receipt can acknowledge a successful submission, including reuse."""
    saved, pending = {}, {}
    for row in log:
        if row.get("actor") != actor:
            continue
        if row["kind"] == "result_proposed":
            saved[row["ref"]] = pending[row["ref"]] = row
        elif row["kind"] == "action" and row["name"] == "propose_result" and row["outcome"] == "EXECUTED":
            ref = row["result"]
            # Reusing an identical submission also makes it the latest one.
            saved[ref] = saved.pop(ref)
            pending[ref] = saved[ref]
        elif row["kind"] == "material_delivered":
            for ref in row["refs"]:
                pending.pop(ref, None)
    return saved, list(pending.values())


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
            "version_ref": pin, "fault_targets": list(row.fault_targets), "evaluations": [],
            **({"mechanism": row.mechanism} if pin not in graph_pins else {}),
        }

    if candidates:
        delivered_reviews = [
            row for row in evaluations(tx, case_id) if row["evaluation"]["target_ref"] in candidates
            and evaluation_delivered(tx, case_id, actor, row["ref"])
        ]
        if delivered_reviews:
            active = current_evaluations(
                tx, case_id, actor, state,
                topology_version=lambda ref: topology_version(structure[ref]) if ref in structure else None,
            )
            for row in delivered_reviews:
                item = row["evaluation"]
                candidates[item["target_ref"]]["evaluations"].append({
                    "ref": row["ref"], "coverage": item["coverage"], "verdict": item["verdict"],
                    "applicable": row["ref"] in active,
                })

    saved, pending = result_feedback(log, actor)
    current = next(reversed(saved.values()), {})
    submitted = [{
        "result_ref": row["ref"], "kind": row["proposal"]["kind"],
        "hypotheses": list(_selected(row["proposal"], candidates)),
        "evaluations": [ref for item in row["proposal"].get("selected", ()) for ref in item["evaluations"]]
                       or row["proposal"].get("evaluations", []),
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
            "selected": [
                {"hypothesis": pin, "anchors": [
                    {key: value for key, value in anchor.items()
                     if value is not None and key in {
                         "device", "object", "entry", "expected_spec", "kind", "fault_kind",
                         "fault_reason", "fault_port", "destination",
                     }}
                    for anchor in anchors
                ]}
                for pin, anchors in selected.items()
            ],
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
    items = proposal.get("selected", ())
    if proposal.get("kind") == "PARTIAL":
        items = [{"hypothesis": pin, "anchors": []} for pin in proposal["hypotheses"]]
    return {item["hypothesis"]: item["anchors"] for item in items if item["hypothesis"] in candidates}
