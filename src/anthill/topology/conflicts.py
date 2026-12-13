"""Identify conflicts in an authorized set of reported relations."""

from anthill.topology.query import EdgeQuery


def _has_relation_conflict(group: EdgeQuery) -> bool:
    return bool(group.summary.conflicting_relation_refs) or any(
        "IDENTITY_CONFLICT" in row.source.reasons for row in group.rows
    )
