r"""P2-C2：Context Need Evaluation 的充分性判断与提交边界。

这些测试固定五件事：

1. **评估不改状态**：`evaluate_context_need()` 只返回结论，`CaseContext` 版本不动；
2. **相关不等于充分**：报告连接、端点不完整、类型不对，都停在 `PARTIAL`；
3. **证据不是关系 ID**：`supporting_refs` 只包含 Ledger 中真实存在的 `evidence_id`；
4. **版本不适用就不能回答**：旧 Epoch 或缺失 Epoch 都不可用于证明当前状态；
5. **提交是单独动作**：只有 `SUFFICIENT` 才会 `RESOLVED`，且引用即评估给出的证据。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from anthill.case.need_evaluation import (
    AssessmentReason,
    ContextNeedAssessment,
    NeedCoverage,
    NeedEvaluationContext,
    evaluate_context_need,
    resolve_need_if_sufficient,
)
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.context import NetworkContextView, initial_network_context, register_relations

_CASE = "case:need-evaluation"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_ANCHOR = VersionAnchor(config_epoch="cfg-1", state_epoch="state-1", observed_at=_NOW)

_CE_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": "eth1"})
_ISP_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "ISP", "name": "eth1"})
_CE_ETH1_UNNAMED = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE"})
_ISP_ETH1_UNNAMED = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "ISP"})
_CE_VRRP = ObjectRef(
    object_type=ObjectType.VRRP_INSTANCE,
    identity={"device": "CE", "interface": "Vlanif120", "vrid": "42", "family": "ipv4"},
)


def _need(
    kind: ContextNeedKind,
    hints: tuple[str, ...] = ("CE", "ISP"),
) -> ContextNeed:
    return ContextNeed(
        need_id="need:1",
        case_id=_CASE,
        kind=kind,
        question="Which concrete context answers this question?",
        purpose="drive the next investigation step",
        related_object_hints=hints,
        related_symptom_indices=(0,),
    )


def _context(*needs: ContextNeed) -> CaseContext:
    return CaseContext(case_id=_CASE, needs=needs or (_need(ContextNeedKind.PHYSICAL_ADJACENCY),))


def _view(*relations: NetworkRelation) -> NetworkContextView:
    return register_relations(initial_network_context(_CASE), relations).view


def _ledger(*records: EvidenceRecord) -> InMemoryEvidenceLedger:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    return ledger


def _evidence(
    evidence_id: str = "evidence:lldp:1",
    *,
    config_epoch: str | None = "cfg-1",
    state_epoch: str | None = "state-1",
    case_id: str = _CASE,
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id="obs:1",
        case_id=case_id,
        subject_key='["INTERFACE","CE","eth1"]',
        fact={"adjacent": True},
        coverage=Coverage(
            domain="CE/eth1/lldp",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(
            config_epoch=config_epoch, state_epoch=state_epoch, observed_at=_NOW
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="lldp/1",
    )


def _link(
    *,
    relation_id: str = "rel:link",
    source: ObjectRef = _CE_ETH1,
    target: ObjectRef = _ISP_ETH1,
    origin: RelationOrigin = RelationOrigin.OBSERVATION_DERIVED,
    source_refs: tuple[str, ...] = ("evidence:lldp:1",),
    anchor: VersionAnchor | None = _ANCHOR,
) -> NetworkRelation:
    return NetworkRelation(
        relation_id=relation_id,
        case_id=_CASE,
        kind=NetworkRelationKind.PHYSICAL,
        relation_type=NetworkRelationType.PHYSICAL_LINK,
        source_object=source,
        target_object=target,
        origin=origin,
        source_refs=source_refs,
        version_anchor=anchor,
    )


def _reported_link() -> NetworkRelation:
    return NetworkRelation(
        relation_id="rel:reported",
        case_id=_CASE,
        kind=NetworkRelationKind.UNSPECIFIED,
        relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
        source_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"}),
        target_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "ISP"}),
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("reported-context:0",),
    )


def _vrrp_binding() -> NetworkRelation:
    return NetworkRelation(
        relation_id="rel:vrrp",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
        source_object=_CE_VRRP,
        target_object=_CE_ETH1,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("evidence:vrrp:1",),
        version_anchor=_ANCHOR,
    )


# ---------------------------------------------------------------- sufficient


def test_applicable_evidence_backed_link_is_sufficient() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link()),
        ledger=_ledger(_evidence()),
        context=NeedEvaluationContext(config_epoch="cfg-1", state_epoch="state-1"),
    )

    assert assessment.coverage is NeedCoverage.SUFFICIENT
    assert assessment.sufficient
    assert assessment.reason is AssessmentReason.COVERED
    assert assessment.supporting_refs == ("evidence:lldp:1",)
    # 关系记录身份是投影，不是证据。
    assert "rel:link" not in assessment.supporting_refs
    assert assessment.considered_relation_ids == ("rel:link",)


def test_logical_binding_with_complete_identity_is_sufficient() -> None:
    need = _need(ContextNeedKind.LOGICAL_RELATION, hints=("Vlanif120", "42"))
    assessment = evaluate_context_need(
        need,
        network_view=_view(_vrrp_binding()),
        ledger=_ledger(_evidence("evidence:vrrp:1")),
    )

    assert assessment.coverage is NeedCoverage.SUFFICIENT
    assert assessment.supporting_refs == ("evidence:vrrp:1",)


# ------------------------------------------------------- related but not enough


def test_reported_connection_is_partial_and_never_resolves_the_need() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    context = _context(need)
    assessment = evaluate_context_need(
        need, network_view=_view(_reported_link()), ledger=_ledger()
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.SOURCE_NOT_EVIDENCE
    assert assessment.supporting_refs == ()
    # PARTIAL 不提交：需求状态与 Case Context 版本都不动。
    assert resolve_need_if_sufficient(context, assessment) is context
    record = context.need("need:1")
    assert record is not None
    assert record.status.value == "PENDING"


def test_incomplete_endpoint_identity_is_partial() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link(source=_CE_ETH1_UNNAMED, target=_ISP_ETH1_UNNAMED)),
        ledger=_ledger(_evidence()),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.IDENTITY_INCOMPLETE


def test_relation_without_real_evidence_is_partial() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link(source_refs=("observation:obs:1",))),
        ledger=_ledger(),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    # 观测 ID 解释不了关系内容：没有对应证据记录就不能当回答依据。
    assert assessment.reason is AssessmentReason.SOURCE_NOT_EVIDENCE
    assert assessment.supporting_refs == ()


def test_protocol_context_is_never_sufficient_from_relations_alone() -> None:
    need = _need(ContextNeedKind.PROTOCOL_CONTEXT, hints=("Vlanif120",))
    assessment = evaluate_context_need(
        need,
        network_view=_view(_vrrp_binding()),
        ledger=_ledger(_evidence("evidence:vrrp:1")),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.CONTEXT_NOT_DECISIVE


def test_no_relation_that_mentions_the_asked_objects_is_insufficient() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY, hints=("SERVER",))
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )

    assert assessment.coverage is NeedCoverage.INSUFFICIENT
    assert assessment.reason is AssessmentReason.NO_RELEVANT_CONTEXT
    assert assessment.considered_relation_ids == ()


# --------------------------------------------------------------- version gates


def test_stale_anchor_cannot_answer_a_newer_target_version() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link()),
        ledger=_ledger(_evidence()),
        context=NeedEvaluationContext(config_epoch="cfg-2", state_epoch="state-1"),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.VERSION_MISMATCH
    assert assessment.supporting_refs == ()


def test_missing_epoch_in_the_anchor_is_not_a_wildcard() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    anchor = VersionAnchor(config_epoch=None, state_epoch="state-1", observed_at=_NOW)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link(anchor=anchor)),
        ledger=_ledger(_evidence()),
        context=NeedEvaluationContext(config_epoch="cfg-1"),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.VERSION_UNKNOWN


def test_stale_evidence_does_not_support_a_current_answer() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link()),
        ledger=_ledger(_evidence(state_epoch="state-9")),
        context=NeedEvaluationContext(config_epoch="cfg-1", state_epoch="state-1"),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.supporting_refs == ()


# -------------------------------------------------------------------- commit


def test_sufficient_assessment_resolves_the_need_with_its_evidence() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    context = _context(need)
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )

    resolved = resolve_need_if_sufficient(context, assessment)

    assert resolved is not context
    assert resolved.revision == context.revision + 1
    record = resolved.need("need:1")
    assert record is not None
    assert record.status.value == "RESOLVED"
    # 保存的正是评估给出的可信材料，不是关系 ID。
    assert record.resolution_refs == ("evidence:lldp:1",)


def test_assessment_cannot_be_committed_to_another_need() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    other = ContextNeed(
        need_id="need:2",
        case_id=_CASE,
        kind=ContextNeedKind.PROTOCOL_CONTEXT,
        question="Which protocol instance owns this address?",
        purpose="identify the protocol context",
        related_object_hints=("CE", "ISP"),
    )
    context = _context(need, other)
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )
    mismatched = ContextNeedAssessment(
        need_id=assessment.need_id,
        kind=other.kind,
        coverage=assessment.coverage,
        reason=assessment.reason,
        supporting_refs=assessment.supporting_refs,
    )

    with pytest.raises(ContractViolation, match="CONTEXT_NEED_ASSESSMENT_MISMATCH"):
        resolve_need_if_sufficient(context, mismatched)


def test_need_and_view_must_belong_to_the_same_case() -> None:
    foreign_link = _link().model_copy(update={"case_id": "case:other"})
    foreign_view = NetworkContextView(
        case_id="case:other", revision=1, relations=(foreign_link,)
    )

    with pytest.raises(ContractViolation, match="CASE_MISMATCH"):
        evaluate_context_need(
            _need(ContextNeedKind.PHYSICAL_ADJACENCY),
            network_view=foreign_view,
            ledger=_ledger(_evidence()),
        )
