from datetime import UTC, datetime

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.case.discovery import DiscoveryPass
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind, ContextNeedStatus
from anthill.contracts.context_pack import ContextEpochs, ContextPack, ContextPackFocus, EpochMatch
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    READ_BGP_ROUTE,
    BgpPeerScope,
    BgpPeerStatusCapability,
    BgpRouteCapability,
    CapabilityRegistry,
    capability_parameters,
    containerlab_capabilities,
)
from anthill.network.context import initial_network_context, register_relations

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


def _peer_relation(record: EvidenceRecord) -> NetworkRelation:
    return NetworkRelation(
        relation_id=f"relation:{record.evidence_id}",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.BGP_PEER_ON_DEVICE,
        source_object=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.2"},
        ),
        target_object=_device("CE"),
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=(record.evidence_id,),
        version_anchor=record.version,
    )


def _need(need_id: str, device: str, *, resolution: str | None = None) -> ContextNeed:
    return ContextNeed(
        need_id=need_id,
        case_id=_CASE,
        kind=ContextNeedKind.LOGICAL_RELATION,
        question=f"Which neighbors are on {device}?",
        purpose="locate the reported adjacency",
        related_object_hints=(device,),
        status=ContextNeedStatus.PENDING if resolution is None else ContextNeedStatus.RESOLVED,
        resolution_refs=() if resolution is None else (resolution,),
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
    reported = NetworkRelation(
        relation_id="relation:reported",
        case_id=_CASE,
        kind=NetworkRelationKind.UNSPECIFIED,
        relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
        source_object=_device("CE"),
        target_object=_device("CORE"),
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("reported:0",),
    )
    lab_declared = reported.model_copy(
        update={
            "relation_id": "relation:lab",
            "origin": RelationOrigin.LAB_DECLARED,
            "source_refs": ("lab:link-1",),
        }
    )
    view = register_relations(
        initial_network_context(_CASE),
        (reported, lab_declared, _peer_relation(old), _peer_relation(current)),
    ).view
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
    context = CaseContext(
        case_id=_CASE,
        revision=2,
        needs=(_need("need:ce", "CE", resolution=current.evidence_id), _need("need:isp", "ISP")),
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
        context=context,
        network_view=view,
        ledger=ledger,
        capabilities=capabilities,
        budget=budget,
        budget_stage="DISCOVERY",
        epochs=_EPOCHS,
    )


def test_pack_keeps_independent_versions_sources_and_usable_facts(materials) -> None:
    pack = build_context_pack(**materials)

    assert pack.investigation_scope.revision == 7
    assert pack.network_context.revision == 4
    assert pack.context_needs.revision == 2
    assert pack.context_needs.resolved[0].resolution_refs == ("ev:current",)
    assert pack.remaining_budget == {BudgetResource.NETWORK_READ: 2}
    assert [item.operation for item in pack.available_capabilities] == [READ_BGP_PEER_STATUS]
    assert pack.available_capabilities[0].parameters["properties"]["scope"]["required"] == [
        "vrf", "afi_safi"
    ]
    assert pack.task_constraints.excluded_fault_targets == ("ISP",)

    relations = {
        item.relation.relation_id: item for item in pack.network_context.relevant_relations
    }
    assert relations["relation:reported"].relation.origin is RelationOrigin.USER_REPORTED
    groups = {group.relation_type: group for group in pack.network_context.relation_groups}
    assert {row.origin for row in groups["REPORTED_CONNECTIVITY"].sources} == {
        RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED,
    }
    assert relations["relation:reported"].epoch_match is EpochMatch.UNKNOWN
    assert groups["BGP_PEER_ON_DEVICE"].historical_count == 1
    assert relations["relation:ev:current"].applicability == "CURRENT"
    assert relations["relation:ev:current"].epoch_match is EpochMatch.MATCH
    assert relations["relation:ev:current"].relation.source_refs == ("ev:current",)

    evidence = {item.evidence_id: item for item in pack.evidence_summary}
    assert "ev:foreign" not in evidence
    assert "ev:old" not in evidence
    (historical,) = [
        row for row in groups["BGP_PEER_ON_DEVICE"].sources
        if row.record_ref == "relation:ev:old"
    ]
    assert historical.applicability == "SUPERSEDED"
    assert historical.evidence_refs == ("ev:old",)
    assert evidence["ev:current"].fact["peer_count"] == 2
    assert "private command transcript" not in pack.model_dump_json()
    assert ContextPack.model_validate_json(pack.model_dump_json()) == pack

    endpoint = relations["relation:ev:current"].relation.source_object
    endpoint.identity["device"] = "CHANGED"
    assert (
        materials["network_view"].relation("relation:ev:current").source_object.identity["device"]
        == "CE"
    )


def test_focused_pack_keeps_matching_peer_and_bounds_evidence(materials) -> None:
    pack = build_context_pack(
        **materials, focus=ContextPackFocus(object_hints=("192.0.2.2",), max_items=1)
    )
    assert pack.context_needs.open == ()
    (relation,) = pack.network_context.relevant_relations
    assert relation.relation.origin is RelationOrigin.OBSERVATION_DERIVED
    assert relation.relation.relation_id == "relation:ev:current"
    assert pack.network_context.relation_groups[0].historical_count == 1
    (record,) = pack.evidence_summary
    assert record.evidence_id == "ev:current"
    assert record.omitted_fact_items == 1
    assert record.fact["peers"] == [{"peer": "192.0.2.2", "remote_as": 65002, "state": "Idle"}]


def test_context_pack_rejects_a_foreign_case_state(materials) -> None:
    materials["context"] = CaseContext(case_id="another-case")

    with pytest.raises(ContractViolation, match="CASE_MISMATCH"):
        build_context_pack(**materials)


def test_pack_cannot_pair_a_discovery_delta_with_newer_case_state(materials) -> None:
    previous = DiscoveryPass(
        case_id=_CASE,
        context=materials["context"],
        network_view=materials["network_view"],
    )
    materials["context"] = CaseContext(case_id=_CASE, revision=3)

    with pytest.raises(ContractViolation, match="DISCOVERY_SNAPSHOT_MISMATCH"):
        build_context_pack(**materials, discovery=previous)


def test_pack_exposes_all_default_capability_parameter_contracts(materials) -> None:
    registry = containerlab_capabilities()
    operations = frozenset(registry.operations)
    materials["capabilities"] = registry
    materials["case"] = materials["case"].model_copy(update={
        "task": materials["case"].task.model_copy(update={
            "allowed_operations": operations, "denied_operations": frozenset(),
        })
    })
    pack = build_context_pack(**materials)
    contracts = {item.operation: item.parameters for item in pack.available_capabilities}
    assert len(contracts) == 7
    assert all(value is not None for value in contracts.values())
    bgp = contracts[READ_BGP_ROUTE]
    scope = bgp["properties"]["scope"]
    assert scope["required"] == ["vrf", "afi_safi", "table"]
    assert scope["properties"]["vrf"]["minLength"] == 1
    assert set(scope["properties"]["table"]["enum"]) == {
        "loc_rib", "loc-rib", "adj_rib_out", "adj_rib_in_pre_policy",
        "adj_rib_in_post_policy",
    }
    assert bgp["properties"]["args"]["required"] == ["prefix"]
    assert "peer" in bgp["allOf"][0]["else"]["properties"]["args"]["required"]
    assert "address family" in bgp["description"]
    assert contracts["READ_DEVICE_CONFIG"]["properties"]["args"]["required"] == ["section"]
    assert contracts["READ_BGP_PEER"]["properties"]["args"]["required"] == ["peer"]
    for name in ("READ_LLDP_NEIGHBORS", "READ_VRRP_STATUS", READ_BGP_PEER_STATUS):
        assert contracts[name]["properties"]["args"]["additionalProperties"] is False


def test_custom_capability_can_omit_or_supply_parameter_metadata() -> None:
    class Custom:
        pass

    assert capability_parameters(Custom()) is None
    Custom.parameters = {"type": "object"}
    assert capability_parameters(Custom()) == {"type": "object"}


@pytest.mark.parametrize(("table", "peer", "semantics", "valid"), [
    ("loc_rib", None, "exact_prefix", True),
    ("loc-rib", None, "exact_prefix", True),
    ("loc_rib", "192.0.2.1", "exact_prefix", False),
    ("adj_rib_out", None, "exact_prefix", False),
    ("adj_rib_out", "192.0.2.1", "exact_prefix", True),
    ("adj_rib_in_pre_policy", "192.0.2.1", "full_table", False),
])
def test_bgp_contract_agrees_with_runtime(table, peer, semantics, valid) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    capability = containerlab_capabilities().get(READ_BGP_ROUTE)
    args = {"prefix": "192.0.2.0/24", "semantics": semantics}
    if peer is not None:
        args["peer"] = peer
    scope = {"vrf": "default", "afi_safi": "ipv4", "table": table}
    proposal = {"device": "CE", "scope": scope, "args": args}
    schema_valid = not list(jsonschema.Draft202012Validator(
        capability_parameters(capability)
    ).iter_errors(proposal))
    request = ReadRequest(
        request_id="r", case_id="c", device="CE", operation=READ_BGP_ROUTE,
        scope=ReadScope(**scope), args=args,
    )
    if valid:
        capability.validate_request(request)
    else:
        with pytest.raises(ContractViolation):
            capability.validate_request(request)
    assert schema_valid == valid
