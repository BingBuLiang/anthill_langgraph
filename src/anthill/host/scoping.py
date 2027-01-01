"""Initial Scoping handoff policy shared by the legacy and SDK runtimes."""

from anthill.context.feedback import STALL_ROUNDS
from anthill.host.budget import BudgetResource
from anthill.host.history import SCOPING
from anthill.host.legacy_contract import diagnostic_progress, scoping_progress
from anthill.host.time_budget import DiagnosisPhase
from anthill.host.tools import TOOL_CALL_IN_CONTENT
from anthill.topology.tools import TOPOLOGY_WRITE_EVENTS

HANDOFF_ATTEMPTS = 3
SCOPING_CORRECTIONS = 12


def _decision_events(journal, actor):
    """An abandoned input cannot consume a forced handoff or report opportunity."""
    events = [e for e in journal if e.get("actor") == actor]
    abandoned = {e["turn"] for e in events if e["kind"] == "turn_abandoned"}
    if not abandoned:
        return events
    return [e for e in events if e["kind"] != "invoked" or e.get("turn") not in abandoned]


def scoping_handoff(journal, *, actor, observations=(), notice=None, progress=None):
    """Derive the next initial handoff attempt from committed exchanges, including on restart."""
    by_id = {obs.observation_id: obs for obs in observations}
    seen = set()
    archive_intervals = {}
    pending = None
    idle = 0
    material_rounds = topology_rounds = 0
    new_material = changed = evidence_changed = topology_changed = False
    for event in _decision_events(journal, actor):
        kind = event["kind"]
        if kind == "invoked" and (offer := event.get("handoff")):
            # The caller has checked the owner. Only unsuccessful attempts can still be active.
            pending = offer["reason_code"], offer["attempt"] + 1
        elif kind == "model_failure" and event.get("cause_code") == TOOL_CALL_IN_CONTENT:
            idle += 1
            if event["tool_name"] == "handoff" and not pending:
                pending = TOOL_CALL_IN_CONTENT, 1
        elif kind == "response":
            new_material = changed = evidence_changed = topology_changed = False
            topology_rounds += 1
            idle += 1
            if event["outcome"] == "NO_ACTION" and not pending:
                pending = "NO_ACTION", 1
        elif kind == "action":
            name = event["name"]
            if (name == "handoff" and event["outcome"] == "REJECTED"
                    and pending in (None, ("WAIT", 1))):
                pending = "HANDOFF_REJECTED", 2
            if name == "wait" and event["outcome"] == "ACCEPTED" and not pending:
                pending = "WAIT", 1
            fresh = scoping_progress(event, by_id=by_id, seen=seen,
                                     archive_intervals=archive_intervals)
            if fresh:
                idle = 0
            if progress is not None:
                # One response can contain multiple reads and writes in either order.
                if diagnostic_progress(event):
                    changed = True
                    if name in TOPOLOGY_WRITE_EVENTS:
                        topology_rounds = 0
                        topology_changed = True
                    elif name == "record_evidence":
                        evidence_changed = True
                    material_rounds = 0
                    idle = 0
                elif fresh and not new_material:
                    new_material = True
                    if not changed:
                        material_rounds += 1
    if progress is not None:
        progress.update(
            new_material=new_material,
            knowledge_changed=changed,
            evidence_changed=evidence_changed,
            topology_changed=topology_changed,
            material_rounds_without_write=material_rounds,
            rounds_without_topology_change=topology_rounds,
        )
    if pending:
        return pending
    if idle >= STALL_ROUNDS + SCOPING_CORRECTIONS:
        return "SCOPING_STALLED", 1
    if idle >= STALL_ROUNDS and notice is not None:
        notice.update(
            reason_code="SCOPING_STALLED", idle_rounds=idle,
            remaining_corrections=STALL_ROUNDS + SCOPING_CORRECTIONS - idle,
            guidance="No new observations or topology changes in recent turns. "
                     "Continue authorized exploration, record supported structure, "
                     "or hand off with relevant topology references. Do not invent links. "
                     "An empty list is allowed only during a required handoff.",
        )
    return None


def handoff_offer(tx, case_id, owner, *, notice=None, progress=None):
    if tx.instances(case_id)[owner]["capability"] != SCOPING or tx.handoff_count(case_id):
        return None
    journal = tx.diagnosis_events(case_id)
    pending = scoping_handoff(
        journal, actor=owner, observations=tx.observations(case_id), notice=notice,
        progress=progress,
    )
    if pending:
        reason, attempt = pending
    elif tx.execution(case_id)[1].get("phase") == DiagnosisPhase.FINALIZING:
        reason, attempt = "FINALIZING", 1
    else:
        _, ledger = tx.budget(case_id)
        regular = BudgetResource.LLM_REGULAR_CALL
        if ledger.limits.get(regular) is not None:
            if ledger.available(regular) > 0:
                return None
            reason, attempt = "REGULAR_CALLS_EXHAUSTED", 1
        else:
            # With only a hard Case cap, fund the first ordinary turn before setting
            # aside up to three remaining calls. Never raise the actual ceiling.
            if (ledger.available(BudgetResource.LLM_CALL) > HANDOFF_ATTEMPTS
                    or not any(e.get("actor") == owner and (
                        e["kind"] == "response" or e.get("cause_code") == TOOL_CALL_IN_CONTENT
                    ) for e in journal)):
                return None
            reason, attempt = "CASE_CALL_RESERVE", 1
    return {"reason_code": reason, "attempt": attempt}


def scoping_reminder(tx, case_id, progress):
    """Advise initial Scoping without changing the menu or reserving calls."""
    _, ledger = tx.budget(case_id)
    limit = ledger.limits.get(BudgetResource.LLM_CALL)
    used = ledger.used.get(BudgetResource.LLM_CALL, 0)
    # Round each soft threshold up to a whole Case call.
    milestone = limit and any(10 * (used - 1) < n * limit <= 10 * used for n in (3, 4, 5))

    def due(rounds):
        return rounds in (3, 5) or (rounds > 0 and rounds % 8 == 0)

    rounds = progress["rounds_without_topology_change"]
    material_due = (
        progress["new_material"]
        and not progress["knowledge_changed"]
        and due(progress["material_rounds_without_write"])
    )
    if not (milestone or due(rounds) or material_due):
        return None

    topology = tx.topology(case_id)
    nodes, links = len(topology.nodes), len(topology.edges)
    budget = ""
    if milestone and (nodes or 10 * used >= 4 * limit):
        budget = f"Case calls used: {used}/{limit}. "
        if 10 * used >= 4 * limit:
            budget += "Save calls for diagnosis and independent verification. "

    if not nodes:
        if not (budget or material_due):
            return None
        return (
            f"{budget}No physical nodes recorded. Review existing observations. "
            "Use record_evidence and record_topology for confirmed physical structure. "
            "Never invent links."
        )

    if not (budget or due(rounds)):
        return None
    summary = f"Physical topology: {nodes} nodes, {links} relations. "
    if rounds:
        summary += f"No physical change in {rounds} rounds. "
    if rounds >= 8 or (limit and used * 2 >= limit and rounds >= 3):
        instruction = (
            "Prioritize handoff now unless a specific physical gap blocks GDA. "
            "Leave optional evidence and logical checks for diagnosis."
        )
    elif rounds >= 5:
        instruction = (
            "Check only blocking gaps in device identity, port ownership or physical links. "
            "Otherwise hand off now."
        )
    else:
        instruction = "Hand off now if GDA can begin. Additional details can be requested later."
    return budget + summary + "Reuse existing IDs without rewriting them. " + instruction
