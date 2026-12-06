r"""能力透明投影（P0-3）测试。

固定“模型可表达 / 适配器可读 / 策略允许 / 案例已观察到”四个相互独立的面，
避免把“模型能表达”读成“已观察到”：

- 模型能表达 VRRP 关系 ≠ 适配器能采集 VRRP（注册表没有 VRRP 操作）；
- 适配器可读 ≠ 策略允许（registered-but-denied 应从 policy_allowed 掉出）；
- 策略允许 ≠ 案例已观察到；
- 未注册 / 被拒操作的读取在网关层显式得到 `UNSUPPORTED` / `PERMISSION_DENIED`，
  不会回落成本例观测里的“空”。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.case.presentation import render_task_initialization
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind, ContextNeedStatus
from anthill.contracts.context_pack import ContextEpochs, ContextPack
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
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
)
from anthill.network.context import initial_network_context, register_relations

_CASE = "case:transparency"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")


def _device(name: str) -> ObjectRef:
    return ObjectRef(object_type=ObjectType.DEVICE, identity={"device": name})


def _evidence(evidence_id: str, device: str) -> EvidenceRecord:
    subject = BgpPeerScope(device=device, vrf="default", afi_safi="ipv4").domain
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=f"observation:{evidence_id}",
        case_id=_CASE,
        subject_key=subject,
        fact={"peer_count": 1, "peers": [], "raw_output": "transcript"},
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


def _peer_relation() -> NetworkRelation:
    return NetworkRelation(
        relation_id="relation:peer",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.BGP_PEER_ON_DEVICE,
        source_object=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.2"},
        ),
        target_object=_device("CE"),
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("ev:peer",),
        version_anchor=VersionAnchor(
            config_epoch="config:2",
            state_epoch="state:2",
            observed_at=datetime(2026, 11, 21, tzinfo=UTC),
        ),
    )


def _need(need_id: str, device: str) -> ContextNeed:
    return ContextNeed(
        need_id=need_id,
        case_id=_CASE,
        kind=ContextNeedKind.LOGICAL_RELATION,
        question=f"Which neighbors are on {device}?",
        purpose="locate adjacency",
        related_object_hints=(device,),
        status=ContextNeedStatus.PENDING,
    )


@pytest.fixture
def transparency_materials():
    record = _evidence("ev:peer", "CE")
    ledger = InMemoryEvidenceLedger()
    ledger.append_once(record)
    view = register_relations(
        initial_network_context(_CASE),
        (_peer_relation(),),
    ).view
    case = CaseRecord(
        case_id=_CASE,
        task=TaskContract(
            question="Check CE's BGP neighbors",
            goal=DiagnosisGoal.single_symptom("BGP adjacency lost", object_hints=("CE",)),
            readable_devices=frozenset({"CE", "ISP"}),
            # 事件：allowed 含一个未注册操作 VRRP_READ；denied 含一个已注册操作
            # PEER_STATUS。两者不相交（契约不变量）。
            allowed_operations=frozenset({READ_BGP_ROUTE, "VRRP_READ"}),
            denied_operations=frozenset({READ_BGP_PEER_STATUS}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope:transparency",
        case_id=_CASE,
        revision=1,
        observation_targets=frozenset({"CE"}),
    )
    context = CaseContext(
        case_id=_CASE,
        revision=1,
        needs=(_need("need:ce", "CE"),),
    )
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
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
        budget_stage="INITIALIZATION",
        epochs=_EPOCHS,
    )


def test_four_faces_are_separate_and_honest(transparency_materials) -> None:
    pack = build_context_pack(**transparency_materials)
    face = pack.capability_transparency

    # 1) 模型可表达的关系类型包含 VRRP（模型能表达），远大于“已观察到”。
    assert NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE.value in (
        face.model_expressible_relation_types
    )
    assert NetworkRelationType.BGP_PEER_ON_DEVICE.value in face.model_expressible_relation_types

    # 2) 适配器可读 = 注册表操作；注册表没有 VRRP 采集操作，因此适配器无法读 VRRP。
    assert set(face.adapter_can_read_operations) == {READ_BGP_ROUTE, READ_BGP_PEER_STATUS}
    assert "VRRP_READ" not in face.adapter_can_read_operations
    assert not any("VRRP" in op for op in face.adapter_can_read_operations)

    # 3) 策略允许 ⊆ 适配器可读：未注册的 VRRP_READ 掉出，已注册但被策略拒绝的
    #    PEER_STATUS 也在 policy_allowed 里不可见（尽管适配器可读）。
    assert set(face.policy_allowed_operations) == {READ_BGP_ROUTE}
    assert set(face.policy_allowed_operations) <= set(face.adapter_can_read_operations)
    assert READ_BGP_PEER_STATUS in face.adapter_can_read_operations

    # 4) 案例已观察到：只观察到了 BGP 关系与 PEER_STATUS 证据，绝不出现 VRRP。
    assert set(face.observed_relation_types) == {NetworkRelationType.BGP_PEER_ON_DEVICE.value}
    assert set(face.observed_evidence_operations) == {READ_BGP_PEER_STATUS}


def test_transparency_survives_pack_round_trip(transparency_materials) -> None:
    pack = build_context_pack(**transparency_materials)
    assert ContextPack.model_validate_json(pack.model_dump_json()) == pack


def test_initialization_render_shows_faces_and_does_not_claim_vrrp_observed(
    transparency_materials,
) -> None:
    task = transparency_materials["case"].task
    scope = transparency_materials["scope"]
    capabilities = transparency_materials["capabilities"]
    rendered = render_task_initialization(
        task=task,
        scope=scope,
        network_context=transparency_materials["network_view"],
        capabilities=capabilities,
    )
    assert "capability transparency:" in rendered
    assert "model-expressible relation-types:" in rendered
    assert "adapter-can-read operations:" in rendered
    assert "policy-allowed operations:" in rendered
    assert "READ_BGP_ROUTE" in rendered
    # 模型可表达 VRRP 关系，但本 Case 只观察到 BGP 关系：两者必须分开呈现。
    model_line = next(
        line for line in rendered.splitlines() if "model-expressible relation-types:" in line
    )
    assert "VRRP_INSTANCE_ON_INTERFACE" in model_line
    observed_line = next(
        line for line in rendered.splitlines() if "observed relation-types:" in line
    )
    assert "BGP_PEER_ON_DEVICE" in observed_line
    assert "VRRP" not in observed_line
    assert "model-expressible ≠ adapter-readable ≠ policy-allowed ≠ case-observed" in rendered


def test_render_without_registry_states_capabilities_missing(transparency_materials) -> None:
    task = transparency_materials["case"].task
    scope = transparency_materials["scope"]
    rendered = render_task_initialization(task=task, scope=scope)
    assert "capability transparency: (capabilities not provided)" in rendered
