from typing import Annotated

from pydantic import Field, StringConstraints

from anthill.contracts.base import ProposalText, StrictModel
from anthill.host.budget import BudgetResource, charge
from anthill.host.history import material_delivered
from anthill.host.policy import bind_topology
from anthill.topology.query import recalled_structure
from anthill.topology.versions import topology_version


class RecallContext(StrictModel):
    """Recover your history, a message, symptom, topology item, judgment or observation
    metadata by reference. Follow next_cursor. Observation metadata contains no stdout.
    Historical results grant no new citation rights."""

    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description=(
            "Use 'history' to list your completed turns, or T1, T2, etc. for calls and outcomes. "
            "Also accepts message or request ID, symptom ID, observation ID or exact delivered "
            "version of a claim or hypothesis, or a delivered topology node or edge ID."
        ),
    )
    purpose: ProposalText = Field(
        max_length=1600, description="What should this history help you recheck and why?",
    )
    cursor: Annotated[str, StringConstraints(min_length=32, max_length=32)] | None = Field(
        None, description="Use next_cursor from the previous page for the same ref.",
    )


def recall(tx, case_id, actor, selection: RecallContext, *, snapshot, recalled_message, interaction):
    from anthill.context.recall import actor_recall
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    pin = bind_topology(tx, case_id, actor, selection.ref, material_delivered(tx, case_id, actor), field="ref")
    graph = snapshot(tx, case_id)[1] if pin else None
    result = actor_recall(
        tx, case_id, actor, selection,
        interaction=lambda ref: interaction(
            tx, case_id, actor, ref, snapshot(tx, case_id)[1].citation_basis(),
        ),
        message=lambda ref: recalled_message(tx, case_id, actor, ref),
        structure=(lambda ref: recalled_structure(graph, pin)) if graph is not None else None,
    )
    if graph is not None:
        result["_selection_version"] = topology_version(graph.citation_basis())
    return result


PERMISSION_GUIDANCE = {
    "RECALL_CURSOR_INVALID": "Restart recall_context or use the cursor returned for the same target.",
    "RECALL_UNAVAILABLE": "Use a visible message, own turn or exact material reference.",
}
