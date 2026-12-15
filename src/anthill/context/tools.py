from typing import Annotated

from pydantic import Field, StringConstraints

from anthill.context.recall import actor_recall
from anthill.contracts.base import StrictModel
from anthill.host.budget import BudgetResource, charge
from anthill.topology.query import recalled_structure
from anthill.topology.versions import topology_version


class RecallContext(StrictModel):
    """Recall an authorized message, interaction, symptom, observation metadata, topology or
    judgment. Follow next_cursor for more. Unavailable references grant no access."""

    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description=(
            "Message or request ID, own turn ID, symptom ID, observation ID or exact delivered "
            "version of a claim, hypothesis or topology item."
        ),
    )
    cursor: Annotated[str, StringConstraints(min_length=32, max_length=32)] | None = Field(
        None, description="Use next_cursor from the previous page for the same ref.",
    )


def recall(tx, case_id, actor, selection: RecallContext, *, snapshot, recalled_message, epochs):
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    graph = snapshot(tx, case_id)[1] if selection.ref.startswith("topology:") else None
    result = actor_recall(
        tx, case_id, actor, selection, epochs=epochs,
        message=lambda ref: recalled_message(tx, case_id, actor, ref),
        structure=lambda ref: recalled_structure(graph, ref),
    )
    if graph is not None:
        result["_selection_version"] = topology_version(graph.citation_basis())
    return result


PERMISSION_GUIDANCE = {
    "RECALL_CURSOR_INVALID": "Restart recall_context or use the cursor returned for the same target.",
    "RECALL_UNAVAILABLE": "Use a visible message, own turn or exact material reference.",
}
