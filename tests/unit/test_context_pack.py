from datetime import UTC, datetime

import pytest

from anthill.host.budget import BudgetLedger
from anthill.workbench.context_pack import build_context_pack
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs
from anthill.workbench.views import ContextPack, ContextPackFocus
from anthill.evidence.status import CoverageCompleteness, EvidenceOrigin, NegativeProofStatus
from anthill.host.resources import BudgetResource
from anthill.network.read_types import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest, ReadScope
from anthill.topology.relations import (
    RelationInput,
    TopologySource,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.host.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    READ_BGP_ROUTE,
    BgpPeerScope,
    BgpPeerStatusCapability,
    BgpRouteCapability,
    CapabilityRegistry,
    containerlab_capabilities,
)
from anthill.topology.pool import TopologyPool

_CASE = "case:pack"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")


def _device(name: str) -> ObjectRef:
    return ObjectRef(object_type=ObjectType.DEVICE, identity={"device": name})


def _evidence(evidence_id: str, device: str, epoch: int, *, case_id: str = _CASE) -> EvidenceRecord:
    subject = BgpPeerScope(device=device, vrf="default", afi_safi="ipv4").domain
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=f"observation:{evidence_id}",
        case_id=case_id,
        subject_key=subject,
        fact={
            "peer_count": 2,
            "peers": [
                {"peer": "192.0.2.1", "remote_as": 65001, "state": "Established"},
                {"peer": "192.0.2.2", "remote_as": 65002, "state": "Idle"},
            ],
            "raw_output": "private command transcript",
        },
        coverage=Coverage(
            domain=subject,
            completeness=CoverageCompleteness.PARTIAL,
            negative_proof=NegativeProofStatus.UNKNOWN,
        ),
        version=VersionAnchor(
            config_epoch=f"config:{epoch}",
            state_epoch=f"state:{epoch}",
            observed_at=datetime(2026, 11, 21, tzinfo=UTC),
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        # 能力指纹：ContextPack 靠它找回能力做摘要，不再按主体键前缀猜协议。
        capability=READ_BGP_PEER_STATUS,
        parser_version="frr/test",
        semantic_model_version="frr/test",
    )


def _peer_relation(record: EvidenceRecord) -> RelationInput:
    return RelationInput(
               case_id=_CASE,
               relation_type=NetworkRelationType.BGP_PEER_ON_DEVICE,
               source_object=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.2"},
        ),
               target_object=_device("CE"),
               material=TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=(record.evidence_id,)),
           )


@pytest.fixture
def materials():
    current = _evidence("ev:current", "CE", 2)
    old = _evidence("ev:old", "CE", 1)
    unrelated = _evidence("ev:unrelated", "ISP", 2)
    foreign = _evidence("ev:foreign", "CE", 2, case_id="another-case")
    ledger = InMemoryEvidenceLedger()
    for record in (current, old, unrelated, foreign):
        ledger.append_once(record)
    ledger.mark_invalid(old.evidence_id, "old deployment")
    reported = RelationInput(
                   case_id=_CASE,
                   relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
                   source_object=_device("CE"),
                   target_object=_device("CORE"),
                   material=TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("reported:0",)),
               )
    lab_declared = reported.model_copy(
        update={
            "material": TopologySource(origin=RelationOrigin.LAB_DECLARED, refs=("lab:link-1",)),
        }
    )
    view = TopologyPool(case_id=_CASE).ingest((reported, lab_declared, _peer_relation(old), _peer_relation(current)))
    case = CaseRecord(
        case_id=_CASE,
        task=TaskContract(
            question="Check CE's BGP neighbors",
            goal=DiagnosisGoal.single_symptom("BGP adjacency lost", object_hints=("CE",)),
            readable_devices=frozenset({"CE", "ISP"}),
            excluded_fault_targets=frozenset({"ISP"}),
            allowed_operations=frozenset({READ_BGP_PEER_STATUS, "UNREGISTERED"}),
            denied_operations=frozenset({READ_BGP_ROUTE}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope:pack",
        case_id=_CASE,
        revision=7,
        observation_targets=frozenset({"CE"}),
    )
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    budget.reserve("in-flight", {BudgetResource.NETWORK_READ: 1})
    capabilities = CapabilityRegistry(
        [
            BgpPeerStatusCapability(parser_version="frr/test", semantic_model_version="frr/test"),
            BgpRouteCapability(parser_version="frr/test", semantic_model_version="frr/test"),
        ]
    )
    return dict(
        case=case,
        scope=scope,
        network_view=view,
        ledger=ledger,
        capabilities=capabilities,
        budget=budget,
        budget_stage="INITIALIZATION",
        epochs=_EPOCHS,
    )


def test_pack_keeps_independent_versions_and_sources(materials) -> None:
    pack = build_context_pack(**materials)

    assert pack.investigation_scope.revision == 7
    assert pack.remaining_budget == {BudgetResource.NETWORK_READ: 2}
    assert [item.operation for item in pack.available_capabilities] == [READ_BGP_PEER_STATUS]
    assert pack.capability_transparency.policy_allowed_operations == (READ_BGP_PEER_STATUS,)
    assert pack.task_constraints.excluded_fault_targets == ("ISP",)

    edges = {edge.relation_type: edge for edge in pack.topology.edges}
    assert {row.origin for row in edges["REPORTED_CONNECTIVITY"].sources} == {
        RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED,
    }
    [peer] = edges["BGP_PEER_ON_DEVICE"].sources
    assert peer.origin is RelationOrigin.OBSERVATION_DERIVED
    assert peer.applicability == "CURRENT"
    assert peer.material_refs == ("ev:current",)

    evidence = {item.evidence_id: item for item in pack.evidence_summary}
    assert "ev:foreign" not in evidence
    assert "ev:old" not in evidence
    assert evidence["ev:current"].active is True
    assert "private command transcript" not in pack.model_dump_json()
    assert ContextPack.model_validate_json(pack.model_dump_json()) == pack
    assert "discovery_feedback" not in ContextPack.model_fields
    assert all("discovery_intents" not in type(item).model_fields
               for item in pack.available_capabilities)

    edge = edges["BGP_PEER_ON_DEVICE"]
    edge.source_object.identity["device"] = "CHANGED"
    topology = materials["network_view"]
    assert topology.endpoints(topology.edges[edge.id])[0].identity["device"] == "CE"


def test_focused_pack_keeps_matching_peer_and_bounds_evidence(materials) -> None:
    pack = build_context_pack(
        **materials, focus=ContextPackFocus(object_hints=("192.0.2.2",), max_items=1)
    )
    [edge] = pack.topology.edges
    assert edge.relation_type == "BGP_PEER_ON_DEVICE"
    assert edge.sources[0].origin is RelationOrigin.OBSERVATION_DERIVED
    assert edge.sources[0].material_refs == ("ev:current",)
    (record,) = pack.evidence_summary
    assert record.evidence_id == "ev:current"
    assert record.active is True


def test_context_pack_rejects_a_foreign_case_state(materials) -> None:
    materials["network_view"] = TopologyPool(case_id="another-case")

    with pytest.raises(ContractViolation, match="CASE_MISMATCH"):
        build_context_pack(**materials)


@pytest.mark.parametrize(("table", "peer", "semantics", "valid"), [
    ("loc_rib", None, "exact_prefix", True),
    ("loc-rib", None, "exact_prefix", True),
    ("loc_rib", "192.0.2.1", "exact_prefix", False),
    ("adj_rib_out", None, "exact_prefix", False),
    ("adj_rib_out", "192.0.2.1", "exact_prefix", True),
    ("adj_rib_in_pre_policy", "192.0.2.1", "full_table", False),
])
def test_bgp_request_validation_rejects_illegal_view_combinations(
    table, peer, semantics, valid
) -> None:
    capability = containerlab_capabilities().get(READ_BGP_ROUTE)
    args = {"prefix": "192.0.2.0/24", "semantics": semantics}
    if peer is not None:
        args["peer"] = peer
    scope = {"vrf": "default", "afi_safi": "ipv4", "table": table}
    request = ReadRequest(
        request_id="r", case_id="c", device="CE", operation=READ_BGP_ROUTE,
        scope=ReadScope(**scope), args=args,
    )
    if valid:
        capability.validate_request(request)
    else:
        with pytest.raises(ContractViolation):
            capability.validate_request(request)
