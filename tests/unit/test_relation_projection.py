"""Exercise the production relation derivation and the Case-local projected semantics."""

from datetime import UTC, datetime, timedelta

import pytest
from fixtures.config_evidence import SAMPLE_BGP_RAW, produce_config_material

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.case.inventory import AttestedInventory, EndpointAlias
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ObjectRef
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import ContextEpochs, ContextPackFocus
from anthill.contracts.enums import ObjectType, ObservationStatus, TruthValue
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.network import ReadRequest
from anthill.contracts.relations import NetworkRelationType
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import (
    ScopingResult,
    StructuralCandidate,
    StructuralRelationGroup,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger, InvalidationKind
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.context import NetworkContextView
from anthill.network.derivation import relations_from_observation_evidence
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.network.relation_projection import RelationProjection, project_relations

CASE = "case:projection"
NOW = datetime(2026, 11, 26, tzinfo=UTC)
EPOCHS = ContextEpochs(config_epoch="C1", state_epoch="S1")


def lldp(device, port, peer, peer_port, *, suffix="", observed_at=NOW, state="S1"):
    oid = f"obs:{device}{suffix}"
    request = ReadRequest(
        request_id=f"req:{device}{suffix}",
        case_id=CASE,
        device=device,
        operation=READ_LLDP_NEIGHBORS,
    )
    payload = {
        "device": device, "completeness": "COMPLETE",
        "adjacencies": [{
            "local_device": device, "local_interface": port,
            "remote_device": peer, "remote_interface": peer_port,
        }],
    }
    return ObservationRecord(
        observation_id=oid,
        request_id=request.request_id,
        case_id=CASE,
        device=device,
        operation=READ_LLDP_NEIGHBORS,
        status=ObservationStatus.SUCCEEDED,
        collected_at=observed_at,
        payload=payload | {"config_epoch": "C1", "state_epoch": state},
        request=request,
    )


def inventory(*aliases, ref="inventory:laboratory"):
    devices = frozenset({"A", "B", "C"})
    return AttestedInventory(
        source_ref=ref,
        lab_name="laboratory",
        devices=devices,
        config_epoch="C1",
        endpoint_aliases=tuple(
            EndpointAlias(
                observation_id=obs.observation_id,
                reporter=obs.device,
                reported_device=reported,
                reported_interface=port,
                device=target,
                interface=port,
            )
            for obs, reported, port, target in aliases
        ),
    )


def project_lldp(observations, inventories=(), epochs=EPOCHS, *, devices=None):
    capabilities = containerlab_capabilities()
    interpreter = ObservationInterpreter(capabilities)
    ledger = InMemoryEvidenceLedger()
    relations = []
    for observation in observations:
        records = interpreter.interpret_result(observation.request, observation).records
        for record in records:
            ledger.append_once(record)
        relations.extend(relations_from_observation_evidence(observation, records).relations)
    view = NetworkContextView(case_id=CASE, relations=tuple(relations))
    return view, project_relations(
        view=view,
        results=(),
        observations=observations,
        spans=(),
        ledger=ledger,
        capabilities=capabilities,
        epochs=epochs,
        inventories=inventories,
        devices=devices,
    )


def detail(projection: RelationProjection, ref: str) -> StructuralRelationGroup:
    group = projection.detail(ref)
    assert group is not None
    return group


def test_same_remote_name_stays_local_until_attested_and_versions_are_rechecked():
    a = lldp("A", "a1", "shared-name", "b1")
    a2 = lldp("A", "a1", "shared-name", "b1", suffix="repeat")
    c = lldp("C", "c1", "shared-name", "b1")
    aliases = inventory((a, "shared-name", "b1", "B"), (a2, "shared-name", "b1", "B"))

    view, initial = project_lldp((a, a2, c))
    assert len(initial.groups) == 3
    assert {row.relation_type for row in view.relations} == {NetworkRelationType.NEIGHBOR_REPORTED}
    assert all("device" not in row.target_object.identity for row in view.relations)
    _, resolved = project_lldp((a, a2, c), (aliases,))
    assert len(resolved.groups) == 2
    group = detail(resolved, view.relations[0].relation_id)
    assert group.target_object.identity == {"device": "B", "name": "b1"}
    assert group.record_count == group.root_observation_count == 2
    assert group.sources[0].alias_refs == (aliases.source_ref,)
    assert view.relations[0].target_object.identity["reported_device"] == "SHARED-NAME"
    assert group.compositions[0].unmet_premises[0].reason == "REVERSE_QUERY_NOT_OBSERVED"

    _, changed = project_lldp(
        (a, a2, c),
        (aliases,),
        ContextEpochs(
            config_epoch="C2",
            state_epoch="S2",
        ),
    )
    assert len(changed.groups) == 3
    restored = detail(changed, view.relations[0].relation_id)
    assert "reported_device" in restored.target_object.identity
    assert not restored.sources[0].alias_refs
    assert restored.sources[0].applicability == "STALE"

    competing = inventory((a, "shared-name", "b1", "C"), ref="inventory:competing")
    _, ambiguous = project_lldp((a, a2), (aliases, competing))
    group = detail(ambiguous, view.relations[0].relation_id)
    assert "reported_device" in group.target_object.identity
    assert "IDENTITY_CONFLICT" in group.sources[0].reasons
    assert set(group.sources[0].alias_refs) == {aliases.source_ref, competing.source_ref}


@pytest.mark.parametrize(
    ("mode", "reverse_port", "when", "state", "premise"),
    (
        ("reciprocal", "b1", NOW, "S1", "SATISFIED"),
        ("incompatible-time", "b1", NOW + timedelta(minutes=3), "S1", "UNKNOWN"),
        ("incompatible-version", "b1", NOW, "S2", "UNKNOWN"),
        ("scoped-table-omits-port", "b2", NOW, "S1", "REFUTED"),
    ),
)
def test_reciprocity_requires_both_directions_and_a_joint_slice(
    mode,
    reverse_port,
    when,
    state,
    premise,
):
    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", reverse_port, "A", "a1", observed_at=when, state=state)
    aliases = inventory((a, "B", "b1", "B"), (b, "A", "a1", "A"))
    view, projected = project_lldp((a, b), (aliases,))

    assert len(projected.groups) == 2
    projection = detail(projected, view.relations[0].relation_id)
    corroboration = projection.compositions[0]
    reverse = corroboration.required_premises[-1]
    assert reverse.status == premise
    assert (len(corroboration.supporting_relation_refs) == 2) == (mode == "reciprocal")
    assert projection.relation_type == "NEIGHBOR_REPORTED"
    if mode == "scoped-table-omits-port":
        assert reverse.evidence_refs and reverse.observation_refs == (b.observation_id,)


def test_reverse_transport_failure_leaves_an_unknown_premise():
    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b1", "A", "a1").model_copy(update={"status": ObservationStatus.FAILED})
    view, projected = project_lldp((a, b), (inventory((a, "B", "b1", "B")),))
    required = detail(projected, view.relations[0].relation_id).compositions[0].unmet_premises[0]
    assert required.status == "UNKNOWN"
    assert required.reason == "REVERSE_QUERY_FAILED"


def config_candidates(relations, material) -> tuple[StructuralCandidate, StructuralCandidate]:
    template = relations[0]
    identities = template.source_object.identity
    target = template.target_object
    applicable = StructuralCandidate(
        source_object=template.source_object,
        target_object=target,
        relation_type=template.relation_type.value,
        interpretation="An explicit configuration attachment was reported.",
        conditions=("Check the peer direction.",),
        evidence_refs=(material.evidence_id,),
    )
    alternative = applicable.model_copy(
        update={
            "source_object": ObjectRef(
                object_type=ObjectType.ROUTING_POLICY,
                identity=identities | {"policy_name": "UNSUPPORTED-POLICY"},
            ),
        }
    )
    return applicable, alternative


def committed_scoping(candidates, *, index=1):
    return ScopingResult.model_validate(
        {
            "delegation_id": f"delegate:{index}",
            "goal": {
                "objective": "Inspect config policy and peer dependencies.",
                "known_objects": [candidates[0].target_object],
                "structural_unknowns": ["Confirm the applicable binding."],
                "expected_result": "Show the current attachment.",
                "boundary_devices": ["CE"],
            },
            "outcome": "PARTIAL",
            "stop_reason": "RETURN_RESULT",
            "case_revision": index,
            "scope_revision": 0,
            "network_revision": 0,
            "model_calls": 1,
            "physical_reads": 0,
            "evidence_accesses": 0,
            "summary": "Review the import direction.",
            "unresolved": ["Check the exact policy."],
            "candidates": candidates,
        }
    )


def test_current_config_conflict_preserves_both_sources_and_blocks_premise():
    raw = SAMPLE_BGP_RAW.replace(
        b"  neighbor 192.0.2.6 route-map FROM-ISP in\n",
        b"  neighbor 192.0.2.6 route-map FROM-ISP in\n  neighbor 192.0.2.6 route-map SECOND in\n",
    )
    observation, records = produce_config_material(raw, CASE, "obs:config", "CE")
    ledger = InMemoryEvidenceLedger()
    for row in records:
        ledger.append_once(row)
    relations = relations_from_observation_evidence(observation, records).relations
    first = next(
        row for row in relations if row.source_object.identity["policy_name"] == "FROM-ISP"
    )
    candidate = config_candidates((first,), ledger.get(first.source_refs[0]))[0]
    result = committed_scoping((candidate,))
    capabilities = containerlab_capabilities()

    def project() -> StructuralRelationGroup:
        projected = project_relations(
            view=NetworkContextView(case_id=CASE, relations=relations),
            results=(result,),
            observations=(observation,),
            spans=(),
            ledger=ledger,
            invalidations=ledger.invalidations,
            capabilities=capabilities,
            epochs=EPOCHS,
        )
        return detail(projected, "candidate:delegate:1:0")

    group = project()
    assert group.record_count == 2 and group.root_observation_count == 1
    assert len(group.conflicting_relation_refs) == 1
    assert group.sources[0].disposition == "DISPUTED"
    assert group.compositions[0].unmet_premises[0].status == "UNKNOWN"
    case = CaseRecord(
        case_id=CASE,
        task=TaskContract(
            question="Which policy is bound to CE?",
            goal=DiagnosisGoal.single_symptom("Policy question", object_hints=("CE",)),
            readable_devices=frozenset({"CE"}),
            allowed_operations=frozenset({"READ_DEVICE_CONFIG"}),
        ),
    )
    view = NetworkContextView(case_id=CASE, relations=relations)
    pack = build_context_pack(
        case=case,
        scope=InvestigationScope(
            case_id=CASE,
            scope_id="scope:budget",
            revision=0,
            observation_targets=frozenset({"CE"}),
        ),
        context=CaseContext(case_id=CASE),
        network_view=view,
        ledger=ledger,
        capabilities=capabilities,
        budget=BudgetLedger({}),
        budget_stage="VERIFICATION",
        epochs=EPOCHS,
        observations=(observation,),
        focus=ContextPackFocus(relation_refs=(first.relation_id,), max_items=1),
        relation_projection=project_relations(
            view=view,
            results=(result,),
            observations=(observation,),
            spans=(),
            ledger=ledger,
            capabilities=capabilities,
            epochs=EPOCHS,
        ),
    )
    (visible,) = pack.network_context.relation_groups
    assert visible.conflicting_relation_refs == group.conflicting_relation_refs
    assert visible.sources[0].disposition == "DISPUTED"
    assert not pack.network_context.relevant_relations
    assert pack.network_context.omitted_relevant_conflict_groups == 1
    opposing = next(
        row for row in relations if row.relation_id == group.conflicting_relation_refs[0]
    )
    ledger.mark_invalid(opposing.source_refs[0], "withdrawn", kind=InvalidationKind.RELIABILITY)
    group = project()
    assert group.sources[0].disposition == "CONFIRMED"
    assert not group.conflicting_relation_refs
    assert not group.compositions[0].unmet_premises


def test_finding_is_consumed_by_exact_binding_and_cannot_create_network_relation():
    observation, records = produce_config_material(SAMPLE_BGP_RAW, CASE, "obs:config", "CE")
    ledger = InMemoryEvidenceLedger()
    for row in records:
        ledger.append_once(row)
    relations = relations_from_observation_evidence(observation, records).relations
    candidate = config_candidates(relations, ledger.get(relations[0].source_refs[0]))[0]
    result = committed_scoping((candidate,))
    claim = AtomicClaim.model_validate(
        {
            "predicate": "RELATION_EXISTS",
            "subject": candidate.target_object,
            "scope": {"device": "CE"},
            "args": {
                "relation_type": candidate.relation_type,
                "policy": candidate.source_object.model_dump(mode="json"),
            },
        }
    )
    finding = VerificationFinding(
        finding_id="finding:trusted",
        claim_id="claim:fixture",
        evaluation=EvaluationContext(
            config_epoch=EPOCHS.config_epoch,
            state_epoch=EPOCHS.state_epoch,
            checker_model_version="frr-explicit-peer-policy-binding-v1",
        ),
        predicate_truth=TruthValue.TRUE,
        assertion_truth=TruthValue.TRUE,
        evidence_refs=list(candidate.evidence_refs),
        positive_evidence_refs=list(candidate.evidence_refs),
        checker_version="1",
        checker_id="core.route-map-bound-to-peer.v1",
    )

    def project(check):
        projected = project_relations(
            view=NetworkContextView(case_id=CASE),
            results=(result,),
            observations=(observation,),
            spans=(),
            ledger=ledger,
            capabilities=containerlab_capabilities(),
            epochs=EPOCHS,
            findings=((claim, check),),
        )
        return detail(projected, "candidate:delegate:1:0").sources[0]

    source = project(finding)
    assert source.disposition == "CONFIRMED" and source.origin == "AGENT_PROPOSED"
    assert source.required_premises[0].finding_refs == (finding.finding_id,)
    assert (
        project(
            finding.model_copy(
                update={
                    "predicate_truth": TruthValue.INCONSISTENT,
                }
            )
        )
        .required_premises[0]
        .status
        == "UNKNOWN"
    )
    ledger.mark_invalid(candidate.evidence_refs[0], "superseded", kind=InvalidationKind.SUPERSEDED)
    assert project(finding).disposition == "UNVERIFIED"


def test_candidate_revision_preserves_record_and_old_source():
    observation, records = produce_config_material(SAMPLE_BGP_RAW, CASE, "obs:config", "CE")
    ledger = InMemoryEvidenceLedger()
    for row in records:
        ledger.append_once(row)
    relations = relations_from_observation_evidence(observation, records).relations
    correct, incorrect = config_candidates(relations, ledger.get(relations[0].source_refs[0]))
    earlier = committed_scoping((incorrect,))
    revised = correct.model_copy(update={"revises": "candidate:delegate:1:0"})
    later = committed_scoping((revised,), index=2)
    projection = project_relations(
        view=NetworkContextView(case_id=CASE, relations=relations),
        results=(earlier, later),
        observations=(observation,),
        spans=(),
        ledger=ledger,
        capabilities=containerlab_capabilities(),
        epochs=EPOCHS,
    )
    prior = detail(projection, "candidate:delegate:1:0").sources[0]
    current = detail(projection, "candidate:delegate:2:0").sources[0]
    assert prior.applicability == "SUPERSEDED" and prior.candidate == incorrect
    assert current.disposition == "CONFIRMED" and current.candidate is not None
    assert current.candidate.revises == prior.record_ref
    assert prior.evidence_refs == current.evidence_refs


def test_expiring_inventory_attestation_leaves_the_observed_endpoint_untouched():
    a = lldp("A", "a1", "B", "b1")
    supplied = inventory((a, "B", "b1", "B"))
    expiring = supplied.model_copy(
        update={
            "endpoint_aliases": (
                supplied.endpoint_aliases[0].model_copy(
                    update={"valid_until": NOW + timedelta(seconds=1)}
                ),
            )
        }
    )
    view, _ = project_lldp((a,))
    capabilities = containerlab_capabilities()
    ledger = InMemoryEvidenceLedger()
    assert a.request is not None
    for evidence in ObservationInterpreter(capabilities).interpret_result(a.request, a).records:
        ledger.append_once(evidence)

    def at(time):
        return (
            project_relations(
                view=view,
                results=(),
                observations=(a,),
                spans=(),
                ledger=ledger,
                capabilities=capabilities,
                inventories=(expiring,),
                epochs=EPOCHS,
                evaluated_at=time,
            )
            .groups[0]
            .summary.target_object.identity
        )

    assert at(NOW)["device"] == "B"
    assert at(NOW + timedelta(seconds=1)) == view.relations[0].target_object.identity


def test_p1c_path_honors_joint_time_and_bounds():
    from anthill.contracts.paths import PathGoal
    from anthill.network.path_reconstruction import reconstruct_path

    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b2", "C", "c1", observed_at=NOW + timedelta(minutes=2))
    _, projection = project_lldp((a, b), (inventory((a, "B", "b1", "B"), (b, "C", "c1", "C")),))
    goal = PathGoal.model_validate({
        "kind": "TOPOLOGICAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "C"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "A"}},
    })
    partial = reconstruct_path(goal, projection, lambda _: None)
    assert partial.completeness == "PARTIAL" and partial.paths[0].reaches_target
    assert partial.paths[0].joint_applicability == "UNKNOWN"
    assert all(hop.direction == "INVERSE_QUERY" for hop in partial.paths[0].hops)
    assert partial.paths[0].hops[0].original_source.identity["device"] == "B"
    limited = reconstruct_path(goal.model_copy(update={"max_hops": 1}), projection, lambda _: None)
    assert limited.search_limited and not limited.paths[0].reaches_target
    assert any(gap.reason == "SEARCH_LIMIT_REACHED" for gap in limited.gaps)
    expired = reconstruct_path(goal, projection, lambda _: None, deadline=0)
    assert expired.search_limited and expired.completeness == "UNKNOWN"
    assert expired.gaps[-1].reason == "DEADLINE_EXCEEDED"


def test_p1c_same_name_without_attestation_never_joins():
    from anthill.contracts.paths import PathGoal
    from anthill.network.path_reconstruction import reconstruct_path

    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b2", "C", "c1")
    _, projection = project_lldp((a, b), (inventory((b, "C", "c1", "C")),))
    goal = PathGoal.model_validate({
        "kind": "TOPOLOGICAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "A"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "C"}},
    })
    partial = reconstruct_path(goal, projection, lambda _: None)
    assert partial.completeness == "PARTIAL"
    assert len(partial.paths[0].hops) == 1 and not partial.paths[0].reaches_target
    assert any(gap.reason == "IDENTITY_GAP" for gap in partial.gaps)


def test_p1c_refuted_binding_is_reported_without_positive_traversal():
    from anthill.contracts.paths import PathGoal, PathKind
    from anthill.network.path_reconstruction import reconstruct_path

    observation, records = produce_config_material(SAMPLE_BGP_RAW, CASE, "obs:config", "CE")
    ledger = InMemoryEvidenceLedger()
    for evidence in records:
        ledger.append_once(evidence)
    relations = relations_from_observation_evidence(observation, records).relations
    _, incorrect = config_candidates(relations, ledger.get(relations[0].source_refs[0]))
    result = committed_scoping((incorrect,))
    projection = project_relations(
        view=NetworkContextView(case_id=CASE, relations=relations),
        results=(result,), observations=(observation,), spans=(), ledger=ledger,
        capabilities=containerlab_capabilities(), epochs=EPOCHS,
    )
    path = reconstruct_path(PathGoal(
        kind=PathKind.CONFIGURATION_DEPENDENCY, start=incorrect.target_object,
        target=incorrect.source_object, policy_stage="bgp_import",
    ), projection, ledger.get)
    assert path.completeness == "PARTIAL"
    assert not any(item.reaches_target for item in path.paths)
    assert any("candidate:delegate:1:0" in gap.relation_refs and gap.reason == "CONFLICT_GAP"
               for gap in path.gaps)


@pytest.mark.parametrize("problem,expected", [
    (None, "CURRENT"), ("epoch", "STALE"), ("archive", "INVALIDATED"),
    ("wrong_operation", "INVALIDATED"), ("unreliable", "INVALIDATED"),
    ("denied", None),
])
def test_raw_evidence_basis_preserves_scoping_candidate_authority(problem, expected):
    from anthill.contracts.network import READ_CLI
    from anthill.contracts.observations import RawOutputRef

    request = ReadRequest(case_id=CASE, request_id="req:raw", device="CE",
                          operation=READ_CLI, args={"command": "show ip bgp summary"})
    root = ObservationRecord(
        observation_id="obs:raw", case_id=CASE, request_id=request.request_id, device="CE",
        operation=READ_CLI, request=request, status=ObservationStatus.SUCCEEDED,
        collected_at=NOW, payload={"config_epoch": "C1", "state_epoch": "S1"},
        raw_archive_status="AVAILABLE",
        raw_output_refs=(RawOutputRef(stream="stdout", digest="a" * 64, captured_bytes=40,
                                      capture_complete=True),),
    )
    capabilities = containerlab_capabilities()
    [material] = ObservationInterpreter(capabilities).interpret_result(request, root).records
    if problem == "archive":
        root = root.model_copy(update={"raw_archive_status": "FAILED", "raw_output_refs": ()})
    if problem == "wrong_operation":
        material = material.model_copy(update={"fact": {**material.fact, "source_operation": "READ_OTHER"}})
    ledger = InMemoryEvidenceLedger()
    ledger.append_once(material)
    if problem == "unreliable":
        ledger.mark_invalid(material.evidence_id, "Capture failed integrity checks", kind=InvalidationKind.RELIABILITY)
    candidate = StructuralCandidate.model_validate({
        "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
        "source_object": {"object_type": "ROUTING_POLICY", "identity": {"device": "CE", "policy_name": "P"}},
        "target_object": {"object_type": "BGP_PEER", "identity": {"device": "CE", "peer": "192.0.2.6"}},
        "interpretation": "Possible inbound attachment from the raw output.",
        "conditions": ["The local output describes the relevant session."],
        "evidence_refs": [material.evidence_id],
    })
    view = NetworkContextView(case_id=CASE)
    projection = project_relations(
        view=view, results=(committed_scoping((candidate,)),), observations=(root,), spans=(),
        ledger=ledger, capabilities=capabilities, invalidations=ledger.invalidations,
        epochs=EPOCHS.model_copy(update={"state_epoch": "S2"}) if problem == "epoch" else EPOCHS,
        permits=lambda _: problem != "denied",
    )
    group = projection.detail("candidate:delegate:1:0")
    if expected is None:
        assert group is None
    else:
        source = group.sources[0]
        assert source.applicability == expected
        assert source.origin == "AGENT_PROPOSED"
        assert source.disposition == "UNVERIFIED"
        assert not any(row.trusted for group in projection.groups for row in group.rows)


def test_p1_observed_reciprocal_path_retains_sources_and_operational_uncertainty():
    from anthill.contracts.paths import PathGoal, PathKind
    from anthill.network.path_reconstruction import reconstruct_path

    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b1", "A", "a1")
    view, projection = project_lldp(
        (a, b), (inventory((a, "B", "b1", "B"), (b, "A", "a1", "A")),)
    )
    goal = PathGoal.model_validate({
        "kind": "TOPOLOGICAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "A"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "B"}},
    })
    result = reconstruct_path(goal, projection, lambda _: None)
    assert result.completeness == "COMPLETE"
    assert result.operational_status == "UNVERIFIED"
    hop = result.paths[0].hops[0]
    assert hop.corroborated and hop.relation_type == "NEIGHBOR_REPORTED"
    assert set(hop.record_refs) == {relation.relation_id for relation in view.relations}
    assert set(hop.observation_refs) == {a.observation_id, b.observation_id}
    assert hop.evidence_refs and hop.alias_refs == ("inventory:laboratory",)
    assert result.paths[0].root_observation_count == 2

    behavior = reconstruct_path(
        goal.model_copy(update={"kind": PathKind.BEHAVIOR_CANDIDATE}), projection, lambda _: None
    )
    assert behavior.completeness == "PARTIAL"
    assert behavior.paths[0].reaches_target
    assert any(gap.reason == "CAPABILITY_GAP" for gap in behavior.gaps)
    assert behavior.operational_status == "UNVERIFIED"

    missing = reconstruct_path(
        goal.model_copy(update={
            "target": ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "C"})
        }),
        projection, lambda _: None,
    )
    assert missing.completeness == "PARTIAL" and not missing.paths[0].reaches_target
    assert any(gap.reason == "RELATION_GAP" for gap in missing.gaps)


def test_p1_candidate_only_path_stays_partial_and_unverified():
    from anthill.contracts.paths import PathGoal
    from anthill.network.path_reconstruction import reconstruct_path

    a = lldp("A", "a1", "B", "b1")
    capabilities = containerlab_capabilities()
    records = ObservationInterpreter(capabilities).interpret_result(a.request, a).records
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    relation = relations_from_observation_evidence(a, records).relations[0]
    candidate = StructuralCandidate(
        source_object=relation.source_object,
        target_object=relation.target_object,
        relation_type="NEIGHBOR_REPORTED",
        interpretation="Possible local neighbor.",
        conditions=("Confirm the connection.",),
        evidence_refs=(records[0].evidence_id,),
    )
    projection = project_relations(
        view=NetworkContextView(case_id=CASE), results=(committed_scoping((candidate,)),),
        observations=(a,), spans=(), ledger=ledger, capabilities=capabilities, epochs=EPOCHS,
        inventories=(inventory((a, "B", "b1", "B")),),
    )
    goal = PathGoal.model_validate({
        "kind": "TOPOLOGICAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "A"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "B"}},
    })
    result = reconstruct_path(goal, projection, ledger.get)
    assert result.completeness == "PARTIAL" and result.paths[0].reaches_target
    hop = result.paths[0].hops[0]
    assert hop.origin == "AGENT_PROPOSED" and hop.candidate_disposition == "UNVERIFIED"
    assert hop.candidate_conditions == ("Confirm the connection.",)
    assert not any(row.trusted for group in projection.groups for row in group.rows)
    assert result.operational_status == "UNVERIFIED"



def test_topology_query_cannot_expand_hidden_endpoints_or_cross_epochs():
    observation = lldp("A", "a1", "B", "b1")
    view, visible = project_lldp((observation,), devices=frozenset({"A", "B"}))
    ref = view.relations[0].relation_id
    query = dict(mode="GET_NEIGHBORS", device="A", relation_type=None, offset=0,
                 relation_ref=None, historical=False)
    [group] = visible.topology_groups(**query)
    assert group.sources[0].record_ref == ref
    assert group.sources[0].applicability == "CURRENT"
    _, narrow = project_lldp((observation,), devices=frozenset({"A"}))
    assert not narrow.topology_groups(**query)
    assert narrow.detail(ref) is None
    _, changed = project_lldp(
        (observation,), epochs=ContextEpochs(config_epoch="C2", state_epoch="S2"),
        devices=frozenset({"A", "B"}),
    )
    assert not changed.topology_groups(**query)
    [historical] = changed.topology_groups(**(query | {"historical": True}))
    assert historical.sources[0].applicability == "STALE"


def test_physical_paths_keep_alternatives_when_forwarding_is_unknown():
    from dataclasses import replace

    from anthill.contracts.paths import PathGoal, PathKind
    from anthill.contracts.scoping_discovery import DiscoveryRecord, DiscoverySource
    from anthill.network.path_reconstruction import reconstruct_path

    a_to_b = lldp("A", "a1", "B", "b1")
    b_to_a = lldp("B", "b1", "A", "a1")
    a_to_c = lldp("A", "a2", "C", "c1", suffix=":c")
    c_to_a = lldp("C", "c1", "A", "a2", suffix=":a")
    c_to_b = lldp("C", "c2", "B", "b2", suffix=":b")
    b_to_c = lldp("B", "b2", "C", "c2", suffix=":c")
    unknown = lldp("A", "a3", "unattested", "x", suffix=":unknown")
    _, projection = project_lldp(
        (a_to_b, b_to_a, a_to_c, c_to_a, c_to_b, b_to_c, unknown),
        (inventory(
            (a_to_b, "B", "b1", "B"), (b_to_a, "A", "a1", "A"),
            (a_to_c, "C", "c1", "C"), (c_to_a, "A", "a2", "A"),
            (c_to_b, "B", "b2", "B"), (b_to_c, "C", "c2", "C"),
        ),),
    )
    projection = replace(projection, discoveries=(DiscoveryRecord(
        kind="ATTRIBUTE", ref="discovery:reported-down", object_refs=("obj:a1",),
        objects=(ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "A", "name": "a1"}),),
        content={"name": "state", "value": "Down", "modality": "OPERATIONAL"},
        sources=(DiscoverySource(ref="fixture:window", observation_refs=(a_to_b.observation_id,)),),
        config_epoch="C1", state_epoch="S1", revision=1, delegation_id="fixture",
        provenance="AGENT_PROPOSED", authority="EXPLORATORY",
    ),))
    goal = PathGoal.model_validate({
        "kind": "TOPOLOGICAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "A"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "B"}},
        "max_paths": 5,
    })
    physical = reconstruct_path(goal, projection, lambda _: None)
    assert physical.completeness == "COMPLETE"
    assert any(a_to_b.observation_id in path.hops[0].observation_refs for path in physical.paths)
    assert any(c_to_b.observation_id in hop.observation_refs for path in physical.paths for hop in path.hops)
    forwarding = reconstruct_path(
        goal.model_copy(update={"kind": PathKind.BEHAVIOR_CANDIDATE}), projection, lambda _: None,
    )
    assert forwarding.completeness == "PARTIAL" and forwarding.operational_status == "UNVERIFIED"
    assert any(gap.reason == "CAPABILITY_GAP" for gap in forwarding.gaps)
    assert not any(hop.end is not None and hop.end.identity.get("device") == "unattested"
                   for path in forwarding.paths for hop in path.hops)
