"""Derive GDA coverage feedback from submitted Results and current Case records."""

from anthill.reasoning.graph import EpistemicState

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
