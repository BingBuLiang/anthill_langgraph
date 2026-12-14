"""Evidence identity and shared sources survive without a second lineage snapshot."""

from datetime import UTC, datetime

from anthill.host.budget import BudgetLedger
from anthill.workbench.context_pack import build_context_pack
from anthill.workbench.views import ContextPackFocus
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.status import CoverageCompleteness, EvidenceOrigin, NegativeProofStatus
from anthill.host.resources import BudgetResource
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.host.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerScope,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)
from anthill.topology.pool import TopologyPool

_CASE = "case:pack"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")


def _evidence(evidence_id: str, observation_id: str, *, device: str = "CE") -> EvidenceRecord:
    subject = BgpPeerScope(device=device, vrf="default", afi_safi="ipv4").domain
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id,
        case_id=_CASE,
        subject_key=subject,
        fact={"peer_count": 1, "peers": [{"peer": "192.0.2.1", "state": "Established"}]},
        coverage=Coverage(
            domain=subject,
            completeness=CoverageCompleteness.PARTIAL,
            negative_proof=NegativeProofStatus.UNKNOWN,
        ),
        version=VersionAnchor(
            config_epoch="config:2",
            state_epoch="state:2",
            observed_at=datetime(2026, 11, 21, tzinfo=UTC),
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability=READ_BGP_PEER_STATUS,
        parser_version="frr/test",
    )


def _materials(records: list[EvidenceRecord]) -> dict:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    case = CaseRecord(
        case_id=_CASE,
        task=TaskContract(
            question="Check CE's BGP neighbors",
            goal=DiagnosisGoal.single_symptom("BGP adjacency lost", object_hints=("CE",)),
            readable_devices=frozenset({"CE", "ISP"}),
            allowed_operations=frozenset({READ_BGP_PEER_STATUS}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope:pack",
        case_id=_CASE,
        revision=1,
        observation_targets=frozenset({"CE"}),
    )
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    budget.reserve("in-flight", {BudgetResource.NETWORK_READ: 1})
    capabilities = CapabilityRegistry(
        [BgpPeerStatusCapability(parser_version="frr/test", semantic_model_version="frr/test")]
    )
    return dict(
        case=case,
        scope=scope,
        network_view=TopologyPool(case_id=_CASE),
        ledger=ledger,
        capabilities=capabilities,
        budget=budget,
        budget_stage="INITIALIZATION",
        epochs=_EPOCHS,
    )


def test_same_source_is_deduplicated_not_independent() -> None:
    """同一源观测派生的两条证据：按源去重，明确为已知共享（非独立）。"""
    shared = _evidence("ev:a", "obs:1", device="CE")
    also_shared = _evidence("ev:b", "obs:1", device="CE")
    assert shared.evidence_id != also_shared.evidence_id

    pack = build_context_pack(**_materials([shared, also_shared]))
    assert source_observation_ids([shared, also_shared]) == frozenset({"obs:1"})
    assert {row.observation_id for row in pack.evidence_summary} == {"obs:1"}
    by_id = {item.evidence_id: item for item in pack.evidence_summary}
    assert by_id["ev:a"].shared_source_evidence_count == 2
    assert by_id["ev:b"].shared_source_evidence_count == 2


def test_same_source_never_drops_semantically_distinct_facts() -> None:
    """共享来源的语义不同事实都保留：去重只影响计权，不删除任何事实。"""
    src1 = _evidence("ev:peer-a", "obs:shared", device="CE")
    src2 = _evidence("ev:peer-b", "obs:shared", device="CE")
    src2 = src2.model_copy(
        update={
            "evidence_id": "ev:peer-b",
            # 语义不同：同一条源观测派生出的另一个邻居事实。
            "fact": {"peer_count": 1, "peers": [{"peer": "198.51.100.1", "state": "Idle"}]},
        }
    )

    pack = build_context_pack(**_materials([src1, src2]))

    by_id = {item.evidence_id: item for item in pack.evidence_summary}
    assert set(by_id) == {"ev:peer-a", "ev:peer-b"}
    assert by_id["ev:peer-a"].observation_id == "obs:shared"
    assert by_id["ev:peer-b"].observation_id == "obs:shared"
    assert all(item.shared_source_evidence_count == 2 for item in by_id.values())


def test_distinct_observations_are_not_claimed_independent() -> None:
    """不同观测保留来源标识，不将不同 ID 解释成统计独立。"""
    a = _evidence("ev:a", "obs:1", device="CE")
    b = _evidence("ev:b", "obs:2", device="ISP")
    b = b.model_copy(
        update={
            "subject_key": BgpPeerScope(device="ISP", vrf="default", afi_safi="ipv4").domain,
            "fact": {"peer_count": 1, "peers": [{"peer": "203.0.113.1", "state": "Idle"}]},
        }
    )

    materials = _materials([a, b])
    [local] = build_context_pack(**materials).evidence_summary
    assert local.observation_id == "obs:1"
    pack = build_context_pack(**materials, focus=ContextPackFocus(object_hints=("CE", "ISP")))
    assert source_observation_ids([a, b]) == frozenset({"obs:1", "obs:2"})
    assert {row.observation_id for row in pack.evidence_summary} == {"obs:1", "obs:2"}
    assert all(row.shared_source_evidence_count == 1 for row in pack.evidence_summary)
    assert "independence" not in pack.model_dump_json()


def test_pack_serializes_source_identity_without_a_second_lineage_snapshot() -> None:
    pack = build_context_pack(**_materials([_evidence("ev:a", "obs:1")]))
    serialized = pack.model_dump(mode="json")
    assert "evidence_lineage" not in serialized
    [fact] = serialized["evidence_summary"]
    assert fact["evidence_id"] == "ev:a" and fact["observation_id"] == "obs:1"
    assert type(pack).model_validate_json(pack.model_dump_json()) == pack
