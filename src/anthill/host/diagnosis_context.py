"""Derive GDA's candidate and draft coverage view from existing Case records."""

from json import dumps

from anthill.host.history import material_delivered
from anthill.host.report_authority import current_evaluations, evaluation_delivered, evaluations
from anthill.reasoning.graph import EpistemicState
from anthill.topology.versions import topology_version


def _signature(value, field=None):
    # Order and presentation prose do not constitute a new diagnostic decision.
    if isinstance(value, dict):
        return {key: _signature(item, key) for key, item in value.items()
                if key not in {"summary", "explanation"}}
    if isinstance(value, (list, tuple)):
        items = [_signature(item) for item in value]
        if field in {
            "selected", "anchors", "evaluations", "hypotheses", "basis", "explained_symptoms",
            "alternative_hypotheses", "relation_refs", "limitations", "unresolved",
        }:
            return sorted(items, key=lambda item: dumps(item, sort_keys=True))
        return items
    return value


def result_feedback(log, actor, delivered):
    """Find the latest owned Result and the first undelivered draft of each distinct decision."""
    current, pending, seen = {}, [], set()
    for row in log:
        if row["kind"] != "result_proposed" or row["actor"] != actor:
            continue
        current = row
        signature = dumps(_signature(row["proposal"]), sort_keys=True)
        if signature not in seen and row["ref"] not in delivered:
            pending.append(row)
        seen.add(signature)
    return current, pending


def diagnosis_context(tx, case, actor, structure, *, graph_pins):
    """Return current candidate facts and one advisory per structurally distinct proposal."""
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

    current, pending = result_feedback(log, actor, delivered)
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
            "not_selected": [pin for pin in candidates if pin not in selected],
            "guidance": (
                "If the identified faults were corrected, would the expected behavior return? "
                "Check for unexplained observations, unresolved functional dependencies, "
                "or other candidate mechanisms. "
                "Unselected candidates may compete rather than coexist. "
                "If the present evidence is sufficient, you can FINISH normally. "
                "You do not need to prove that no other faults exist. "
                "Otherwise investigate, verify, revise the Result, or preserve uncertainty."
            ),
        })

    selected = _selected(current.get("proposal", {}), candidates)
    for pin, item in candidates.items():
        item["in_current_result"] = pin in selected

    return {
        "diagnostic_hypotheses": list(candidates.values()),
        "current_result_ref": current.get("ref"),
        **({"diagnostic_coverage": notices} if notices else {}),
    }


def _selected(proposal, candidates):
    # An executed draft is not necessarily admissible. Do not promote unchecked or stale pins.
    items = proposal.get("selected", ())
    if proposal.get("kind") == "PARTIAL":
        items = [{"hypothesis": pin, "anchors": []} for pin in proposal["hypotheses"]]
    return {item["hypothesis"]: item["anchors"] for item in items if item["hypothesis"] in candidates}
