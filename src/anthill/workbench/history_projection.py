"""Identify source references actually present in a projected request or historical argument."""

from collections.abc import Callable

from anthill.communication.delivery import report_wire
from anthill.communication.messages import VerificationReport
from anthill.contracts.observations import OutputStream

_REPORT_SOURCES = {
    "basis_refs", "claim_versions", "material_refs", "observation_refs", "reviewed_report_refs",
}

_REFERENCE_FIELDS = {
    "id",
    "message_id",
    "communication_ref",
    "binding_refs",
    "ingress_binding_refs",
    "alias_refs",
    "after_report_ref",
    "ref",
    "version_ref",
    "source",
    "target",
    "source_ref",
    "report_ref",
    "endpoint_ref",
    "report_observation_refs",
    "address_observation_refs",
    "anchor_refs",
    "resolves",
    "target_ref",
    "reviewed_refs",
    "observation",
    "evidence",
    "span",
    "observation_id",
    "capture_ref",
    "evidence_id",
    "evidence_ref",
    "span_id",
    "span_ref",
    "refs",
    "material_refs",
    "supports",
    "refutes",
    "basis_refs",
    "observation_ids",
    "observation_refs",
    "evidence_refs",
    "span_refs",
    "receipt_refs",
    "source_captures",
    "topology_refs",
    "report_refs",
    "reviewed_report_refs",
    "eligible_hva_report_refs",
    "full_mechanism_refutation_refs",
}


def scan_projected_sources(
    value: object, *, known_reports: dict[str, VerificationReport], source: Callable,
    observation_ids: set[str], archive_ids: set[tuple[str, OutputStream, str, int | None]],
    sent_windows: set[str], skill_slices: set[tuple[str, str, str, str]], host: bool = False,
) -> None:
    """Scan typed slots only; a producer's exact REPORT is not a recipient raw grant."""
    def scan(obj: object, *, refs: bool = False, host: bool = False, graph: bool = False) -> None:
        if isinstance(obj, (list, tuple)):
            for row in obj:
                scan(row, refs=refs, host=host, graph=graph)
        elif isinstance(obj, str):
            if refs:
                source(obj, graph_provenance=graph)
        elif isinstance(obj, dict):
            if isinstance(obs := obj.get("observation_id"), str):
                observation_ids.add(obs)
                for row in (obj, *obj.get("raw_output_refs", ())):
                    digest = row.get("blob_digest", row.get("digest"))
                    stream = row.get("stream")
                    if isinstance(digest, str) and stream in ("stdout", "stderr"):
                        archive_ids.add((obs, stream, digest, row.get("captured_bytes")))
                        if isinstance(receipt := row.get("receipt_id"), str):
                            sent_windows.add(receipt)
            if all(
                isinstance(obj.get(key), str)
                for key in ("skill_id", "section_id", "skill_version", "content_digest")
            ):
                skill_slices.add(
                    tuple(
                        obj[key]
                        for key in (
                            "skill_id",
                            "section_id",
                            "skill_version",
                            "content_digest",
                        )
                    )
                )
            scoped_report = (
                report_wire(known_reports[ref])
                if isinstance((ref := obj.get("report_ref")), str) and ref in known_reports
                else {}
            )
            exact_report = bool(scoped_report) and all(
                key in obj and obj[key] == value for key, value in scoped_report.items()
            )
            for key, item in obj.items():
                if key in {"text", "content", "invalid_refs", "requested_refs", "decisions"}:
                    continue
                # Exact producer provenance in a REPORT is governed by the
                # complete recursive REPORT disclosure gate below. The
                # receiver is not expected to own the producer's Receipt.
                if exact_report and key in _REPORT_SOURCES:
                    continue
                scan(item, refs=key in _REFERENCE_FIELDS, host=host,
                     graph=graph or (host and key == "cognition_graph"))

    scan(value, host=host)



def prior_role_interactions(interactions: list[dict]) -> tuple[dict, ...]:
    """Project the existing bounded summary without raw text, receipts or earlier grants."""
    return tuple(
        {k: row[k] for k in ("tool", "status", "executed", "code", "committed") if k in row}
        for row in interactions[-16:]
    )
