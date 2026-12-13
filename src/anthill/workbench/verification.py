"""Verification views built exclusively from the active recipient grant."""

from collections.abc import Callable, Collection, Iterator, Sequence

from anthill.communication.delivery import report_wire
from anthill.communication.messages import VerificationReport, VerificationRequestPayload
from anthill.evidence.feedback import ReadFeedback
from anthill.workbench.views import ContextPack, ContextPackFocus
from anthill.host.resources import BudgetResource
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.observation_records import ObservationRecord
from anthill.host.assignments import VerificationAssignment
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.workbench import working_set
from anthill.workbench.cognition import cognition_view


def verification_handoffs(
    access, references: Sequence[str], span_refs: Sequence[str], *, projection_source: str,
) -> Iterator[tuple]:
    """Hints are never authority. Resolve every locator again for this grant."""
    locators = dict.fromkeys((observation_id, 0, None) for observation_id in references)
    for ref in span_refs:
        if (span := access.visible_span(ref)) is not None and span.stream == "stdout":
            locators[span.observation_id, span.start_byte, span.end_byte] = None
    for observation_id, start, end in locators:
        if access.archived_stdout_hint(observation_id, include_incomplete=True) is None:
            continue
        state = access.prepare_handoff(observation_id, end, start=start)
        if state is not None and state[0].get("windows"):
            yield ({**state[0], "_projection_source": projection_source}, *state[1:])


def project_verification_windows(
    access, payload: dict, feedbacks: list[dict], fits: Callable[[dict], bool], *,
    explicit: Sequence[str],
) -> list[dict]:
    def fits_windows(windows: list[dict]) -> bool:
        if windows:
            payload["evidence_working_set"] = windows
        else:
            payload.pop("evidence_working_set", None)
        return fits(payload)

    context = payload.get("context", {})
    decisions, associated = working_set.projection_basis(
        context,
        explicit=explicit,
        confirmed_counter_reports=context.get("prior_verification_reports", ()),
    )
    windows = working_set.select_working_set(
        access, feedbacks, fits=fits_windows, terminal=payload.get("execution_phase") == "CLOSING",
        decision_refs=decisions, associated_refs=associated,
    )
    if windows:
        payload["evidence_working_set"] = windows
    else:
        payload.pop("evidence_working_set", None)
    return windows


def verification_focus(
    goal: VerificationRequestPayload, *, devices: Collection[str], reference_cues: tuple[str, ...],
    records: tuple[EvidenceRecord, ...], visible: tuple[ObservationRecord, ...],
    feedback: ReadFeedback | None, delivered: Collection[str],
    received_observations: Collection[str], span_observations: Collection[str],
) -> tuple[ContextPackFocus, tuple[ObservationRecord, ...], tuple[EvidenceRecord, ...], InMemoryEvidenceLedger]:
    material = InMemoryEvidenceLedger()
    # Filter only the ambient view. Search, read and citation checks still
    # operate on the entire granted scope and the actor's actual deliveries.
    focus = set(devices)
    focus.update(device for target in goal.target_bindings for device in target.fault_targets)
    cues = set(reference_cues)
    cues.update(row.observation_id for row in records if row.evidence_id in
                (*goal.evidence_refs, *delivered))
    if feedback:
        cues.add(feedback.observation_id)
    cues.update(received_observations)
    cues.update(span_observations)
    focus.update(row.device for row in visible if row.observation_id in cues)
    observations = tuple(row for row in visible if row.device in focus)
    scoped_observations = {row.observation_id for row in observations}
    records = tuple(row for row in records if row.observation_id in scoped_observations)
    for row in records:
        # Archive-backed projections are delivered by EvidenceAccess with
        # an actor-specific acknowledgement and byte budget.
        if row.fact.get("kind") not in ROUTE_PROJECTION_KINDS:
            material.append_once(row)
    selection = ContextPackFocus(
        object_hints=tuple(sorted(focus)),
        observation_refs=reference_cues,
        evidence_max_items=24,
        evidence_detail_ids=tuple(
            ref
            for ref in (
                *goal.evidence_refs,
                *(feedback.evidence_refs if feedback else ()),
            )
            if ref and material.get(ref) is not None
        ),
    )
    return selection, observations, records, material


def verification_options(
    goal: VerificationRequestPayload, *, records: tuple[EvidenceRecord, ...],
    observations: tuple[ObservationRecord, ...], raw_sources: set[str],
    reference_cues: tuple[str, ...], feedback: ReadFeedback | None,
    permits_raw: Callable[[ObservationRecord], bool], unavailable: Callable[[str], str],
    delivered: Collection[str], normalized_config_devices: Collection[str],
    delivered_windows: list[dict], remaining: dict,
) -> dict:
    raw_text_devices = sorted({
        row.device for row in observations if row.observation_id in raw_sources
    })
    goal_material = {
        row.evidence_id: (
            "STRUCTURED" if row.fact.get("kind") != "raw_cli"
            else "ARCHIVE_INSPECTABLE" if row.observation_id in raw_sources
            else "RAW_CAPTURE_OUTSIDE_ASSIGNMENT" if any(
                origin.observation_id == row.observation_id and not permits_raw(origin)
                for origin in observations
            )
            else "RAW_ARCHIVE_UNAVAILABLE"
        )
        for row in records if row.evidence_id in goal.evidence_refs or (
            feedback and row.evidence_id in feedback.evidence_refs
        )
    }
    omitted_goal_material: dict[str, int] = {}
    for ref in goal.evidence_refs:
        if ref not in goal_material:
            reason = unavailable(ref)
            if reason in {"EVIDENCE_STALE", "EVIDENCE_PROJECTION_UNAVAILABLE"}:
                goal_material[ref] = reason
            else:
                omitted_goal_material[reason] = omitted_goal_material.get(reason, 0) + 1
    return {
        "available": True,
        "raw_text_authorized": bool(raw_text_devices),
        "raw_text_devices": raw_text_devices,
        "reference_cues": list(reference_cues),
        "goal_material_access": goal_material,
        "omitted_goal_material": omitted_goal_material,
        "delivered_evidence_refs": sorted(
            row.evidence_id for row in records
            if row.fact.get("kind") != "raw_cli"
            and row.evidence_id in delivered
        ),
        "normalized_config_devices": sorted(
            normalized_config_devices
        ),
        "delivered_windows": delivered_windows,
        "delivered_projections": [
            {"evidence_id": row.evidence_id, "observation_id": row.observation_id,
             "coverage": row.coverage.model_dump(mode="json"),
             "version": row.version.model_dump(mode="json")}
            for row in records if row.evidence_id in delivered
            and row.fact.get("kind") in ROUTE_PROJECTION_KINDS
        ][-12:],
        "remaining": remaining,
        "query_topology": True,
    }


def verification_view(
    result: ContextPack, *, goal: VerificationRequestPayload, assignment: VerificationAssignment,
    state: EpistemicState, material: Callable, project_sources: Callable,
    prior_reports: Collection[VerificationReport], network_views: dict, remaining_budget: dict,
    records: tuple[EvidenceRecord, ...], observations: tuple[ObservationRecord, ...],
    reference_cues: tuple[str, ...], feedback: ReadFeedback | None, access,
    permits_raw: Callable, unavailable: Callable[[str], str], delivered: Collection[str],
) -> ContextPack:
    """Retain the existing selection rules and keep the grant-specific projection local."""
    raw_sources = {
        row.observation_id for row in observations
        if access and access.archived_stdout_hint(
            row.observation_id, include_incomplete=True,
        ) is not None
    }
    return result.model_copy(
        update={
            "authorized_investigation": {"network_view_capabilities": network_views},
            "prior_verification_reports": project_sources([
                report_wire(report) for report in prior_reports
            ]),
            "cognition_graph": project_sources(cognition_view(
                state, material,
                hypothesis_refs=goal.hypothesis_refs,
                assignment_ref=assignment.assignment_ref,
            )) if state.has_cognition else None,
            "evidence_access_options": verification_options(
                goal, records=records, observations=observations, raw_sources=raw_sources,
                reference_cues=reference_cues, feedback=feedback, permits_raw=permits_raw,
                unavailable=unavailable,
                delivered=delivered,
                normalized_config_devices=assignment.normalized_config_devices,
                delivered_windows=access.delivered_windows(), remaining=access.remaining(),
            ) if access else {},
            "available_capabilities": tuple(
                item
                for item in result.available_capabilities
                if item.operation in assignment.observation_operations
            ),
            "remaining_budget": {
                BudgetResource(resource): amount
                for resource, amount in remaining_budget.items()
            },
        }
    )
