"""Identify contradictions in an authorized set of reported relations."""

from anthill.topology.relations import PremiseStatus
from anthill.topology.query import EdgeQuery


def _has_relation_conflict(group: EdgeQuery) -> bool:
    return (
        bool(group.summary.conflicting_relation_refs)
        or any(
            "IDENTITY_CONFLICT" in row.source.reasons
            for row in group.rows
        )
        or any(
            premise.status is PremiseStatus.REFUTED
            or premise.reason == "REVERSE_TABLE_REPORTS_CONFLICT"
            for composition in group.summary.compositions
            for premise in composition.required_premises
        )
    )
