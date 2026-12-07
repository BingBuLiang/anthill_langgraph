"""Bind model-local cognition refs before admitting a Case turn."""

from collections.abc import Mapping

from anthill.case.references import ReferenceIssue
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
)


def bind_decision_refs(
    action: ConcludeAction | AbstainAction,
    local_refs: Mapping[str, str],
) -> ConcludeAction | AbstainAction:
    def bind(ref: str, kind: str, field: str) -> str:
        if not ref.startswith("local:"):
            return ref
        resolved = local_refs.get(ref)
        if resolved is None or not resolved.startswith(kind + ":"):
            problem = "NOT_FOUND" if resolved is None else "WRONG_TYPE"
            raise ReferenceIssue("DECISION_REF", problem, field, ref)
        return resolved

    if isinstance(action, AbstainAction):
        return action
    return action.model_copy(
        update={
            "selected_hypotheses": tuple(
                bind(ref, "hyp", "selected_hypotheses") for ref in action.selected_hypotheses
            ),
            "anchors": tuple(
                row.model_copy(
                    update={
                        "hypothesis_ref": bind(
                            row.hypothesis_ref, "hyp", f"anchors[{index}].hypothesis_ref"
                        ),
                    }
                )
                for index, row in enumerate(action.anchors)
            ),
            "alternatives": tuple(
                row.model_copy(
                    update={
                        "hypothesis_ref": bind(
                            row.hypothesis_ref, "hyp", f"alternatives[{index}].hypothesis_ref"
                        ),
                    }
                )
                for index, row in enumerate(action.alternatives)
            ),
        }
    )
