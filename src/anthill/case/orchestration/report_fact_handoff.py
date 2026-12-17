"""Bounded delivery of already cited, current normalized interface evidence."""

from collections.abc import Iterable

from anthill.case.orchestration.cognition import evidence_pin
from anthill.case.references import ReferenceIssue
from anthill.contracts.context_pack import EpochMatch, EvidenceSummary
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

MAX_REPORT_FACTS = 5
MAX_REPORT_FACT_BYTES = 4096


def resolve_current_report_fact(session, ref):
    if session.access is None:
        return None
    try:
        row = session.resolve_general_evidence(
            ref,
            "report_fact",
            strict_epochs=True,
            require_delivery=False,
        )
    except ReferenceIssue:
        return None
    if row.fact.get("kind") != VRP_TOPOLOGY_FACT:
        return None
    if not session.access.confirmed_topology_fact(ref, row.fact):
        return None
    return row


def report_fact_is_current(session, ref, fact):
    row = resolve_current_report_fact(session, ref)
    return row is not None and row.fact == fact


def project_report_facts(session, summaries: list[dict], reports: Iterable) -> list[dict]:
    """Populate content, never grant authority; the existing wire ack grants citation."""
    by_id = {row["evidence_id"]: row for row in summaries}
    projected = {}
    remaining = MAX_REPORT_FACT_BYTES
    for report in reports:
        cited = set(report.basis_refs)
        for pin in report.material:
            if len(projected) == MAX_REPORT_FACTS:
                break
            if pin.ref in projected or pin.ref not in cited or not pin.ref.startswith("ev:"):
                continue
            row = resolve_current_report_fact(session, pin.ref)
            if row is None or evidence_pin(row) != pin.version:
                continue
            summary = EvidenceSummary(
                evidence_id=row.evidence_id,
                observation_id=row.observation_id,
                subject_key=row.subject_key,
                origin=row.origin,
                coverage=row.coverage,
                version=row.version,
                epoch_match=EpochMatch.MATCH,
                active=True,
                parser_version=row.parser_version,
                semantic_model_version=row.semantic_model_version,
                fact=row.fact,
                shared_source_evidence_count=by_id.get(pin.ref, {}).get(
                    "shared_source_evidence_count", 1
                ),
            )
            size = len(summary.model_dump_json().encode("utf-8"))
            if size > remaining:
                continue
            remaining -= size
            projected[pin.ref] = summary.model_dump(mode="json")
    return [*projected.values(), *(row for row in summaries if row["evidence_id"] not in projected)]
