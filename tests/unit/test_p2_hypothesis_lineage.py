"""Verify Evidence lineage counts distinct observations without deleting facts."""

from datetime import UTC, datetime

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind, ContextNeedStatus
from anthill.contracts.context_pack import (
    ContextEpochs,
)
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerScope,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)
from anthill.network.context import TopologyPool

_CASE = "case:hyp-lineage"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")


# --------------------------------------------------------------------------
# 构造工具
# --------------------------------------------------------------------------
def _evidence(evidence_id: str, observation_id: str, *, device: str = "CE") -> EvidenceRecord:
    domain = BgpPeerScope(device=device, vrf="default", afi_safi="ipv4").domain
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id,
        case_id=_CASE,
        subject_key=domain,
        fact={"peer_count": 1, "peers": [{"peer": "192.0.2.1", "state": "Established"}]},
        coverage=Coverage(
            domain=domain,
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


def _ledger(records: list[EvidenceRecord]) -> InMemoryEvidenceLedger:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    return ledger



def _task() -> TaskContract:
    return TaskContract(
        question="Check CE's BGP neighbors",
        goal=DiagnosisGoal.single_symptom("BGP adjacency lost", object_hints=("CE",)),
        readable_devices=frozenset({"CE", "ISP"}),
        denied_read_devices=frozenset(),
        excluded_fault_targets=frozenset(),
        allowed_operations=frozenset({READ_BGP_PEER_STATUS}),
    )


def _materials(records: list[EvidenceRecord]) -> dict:
    ledger = _ledger(records)
    case = CaseRecord(
        case_id=_CASE,
        task=_task(),
    )
    scope = InvestigationScope(
        scope_id="scope:pack", case_id=_CASE, revision=1, observation_targets=frozenset({"CE"})
    )
    context = CaseContext(
        case_id=_CASE,
        revision=1,
        needs=(
            ContextNeed(
                need_id="need:ce",
                case_id=_CASE,
                kind=ContextNeedKind.LOGICAL_RELATION,
                question="Which neighbors are on CE?",
                purpose="locate the reported adjacency",
                related_object_hints=("CE",),
                status=ContextNeedStatus.PENDING,
            ),
        ),
    )
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    budget.reserve("in-flight", {BudgetResource.NETWORK_READ: 1})
    capabilities = CapabilityRegistry(
        [BgpPeerStatusCapability(parser_version="frr/test", semantic_model_version="frr/test")]
    )
    return dict(
        case=case,
        scope=scope,
        context=context,
        network_view=TopologyPool(case_id=_CASE),
        ledger=ledger,
        capabilities=capabilities,
        budget=budget,
        budget_stage="VERIFICATION",
        epochs=_EPOCHS,
    )


# --------------------------------------------------------------------------
# 聚合（聚合器 / 不变式 1、2、3）
# --------------------------------------------------------------------------
def test_evidence_lineage_groups_same_source_without_merging_facts():
    first = _evidence("ev:peer-a", "obs:shared")
    second = _evidence("ev:peer-b", "obs:shared").model_copy(update={
        "fact": {"peer_count": 1, "peers": [{"peer": "198.51.100.1", "state": "Idle"}]},
    })
    materials = _materials([first, second])
    pack = build_context_pack(**materials)
    lineage = pack.evidence_lineage
    assert lineage.evidence_count == 2
    assert lineage.source_observation_count == len(source_observation_ids([first, second])) == 1
    assert lineage.shared_source_evidence_count == 2
    assert lineage.unique_source_evidence_count == 0
    [group] = lineage.known_shared_sources
    assert group.observation_id == "obs:shared"
    assert set(group.evidence_ids) == {"ev:peer-a", "ev:peer-b"}
    assert not lineage.independence_unknown and lineage.deduplication_note
    assert type(lineage).model_validate_json(lineage.model_dump_json()) == lineage
    assert {row.evidence_id for row in materials["ledger"].active_for_case(_CASE)} == {
        "ev:peer-a", "ev:peer-b",
    }


def test_cache_replay_shares_observation_and_does_not_grow_source_count():
    rows = [_evidence(ref, "obs:1") for ref in ("ev:a", "ev:b", "ev:replay")]
    assert build_context_pack(**_materials(rows)).evidence_lineage.source_observation_count == 1
