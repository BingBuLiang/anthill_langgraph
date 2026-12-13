r"""L4-P0 验收：证据行只投影身份与定位，事实原文留给已授权的访问工具。

ContextPack 不再承载结构化事实内容。证据行给出 `evidence_id`、主体键、来源、
覆盖、版本与时效；需要字段明细时由证据访问工具按需读取，避免 Workbench
再维护一套摘要算法。

本文件钉住两件仍然有效的行为：

1. 证据行不含 `fact` / `omitted_fact_items`，Pack 序列化后也不出现事实内容；
2. `ContextPackFocus.evidence_detail_ids` 指名已入库证据时把它纳入投影，
   引用未知 evidence_id 时显式 `ContractViolation`——明细请求不触发网络读取。

**负向约束**：断言不依赖真实设备名/策略/IP，fixture 用中性占位值。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from anthill.host.budget import BudgetLedger
from anthill.workbench.context_pack import build_context_pack
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.epochs import ContextEpochs
from anthill.workbench.views import ContextPackFocus, EvidenceSummary
from anthill.evidence.status import CoverageCompleteness, EvidenceOrigin, NegativeProofStatus
from anthill.host.resources import BudgetResource
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.host.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import (
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    READ_DEVICE_CONFIG,
    CapabilityRegistry,
    DeviceConfigCapability,
)
from anthill.topology.pool import TopologyPool

_RTR = "rtr-1"
_RTR_2 = "rtr-2"
_PL = "PL-eth1"
_PREFIX_1 = "198.51.100.0/24"
_PREFIX_2 = "203.0.113.0/24"

_CASE = "case:l4p0"
_OBSERVED_AT = datetime(2026, 11, 26, tzinfo=UTC)


def _prefix_list_fact(
    *,
    entries: tuple[tuple[int, str, str], ...],
    name: str = _PL,
    device: str = _RTR,
) -> dict[str, Any]:
    return {
        "kind": "prefix_list",
        "device": device,
        "name": name,
        "afi_safi": "ipv4",
        "entries": [
            {"sequence": seq, "action": act, "prefix": pfx} for seq, act, pfx in entries
        ],
        "normalization_complete": True,
        "unsupported_features": [],
        "platform_version": "frr/8.4",
    }


def _record(
    evidence_id: str, fact: dict[str, Any], *, subject_device: str = _RTR
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=f"obs:{evidence_id}",
        case_id=_CASE,
        subject_key=f'["PREFIX_LIST","{subject_device}","{fact.get("name", "unknown")}"]',
        fact=fact,
        coverage=Coverage(
            domain="CE/config/bgp",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(observed_at=_OBSERVED_AT),
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability=READ_DEVICE_CONFIG,
        parser_version=CONFIG_PARSER_VERSION,
    )


def _materials(records: tuple[EvidenceRecord, ...]) -> dict[str, Any]:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    return dict(
        case=CaseRecord(
            case_id=_CASE,
            task=TaskContract(
                question="An imported route is missing.",
                goal=DiagnosisGoal.single_symptom(
                    "missing route", object_hints=(_RTR,)
                ),
                readable_devices=frozenset({_RTR}),
            ),
        ),
        scope=InvestigationScope(
            scope_id=f"scope:{_CASE}:1",
            case_id=_CASE,
            revision=1,
            observation_targets=frozenset({_RTR}),
        ),
        network_view=TopologyPool(case_id=_CASE),
        ledger=ledger,
        capabilities=CapabilityRegistry(
            [
                DeviceConfigCapability(
                    parser_version=CONFIG_PARSER_VERSION,
                    semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
                )
            ]
        ),
        budget=BudgetLedger({BudgetResource.NETWORK_READ: 4}),
        budget_stage="INITIALIZATION",
        epochs=ContextEpochs(config_epoch="config:1", state_epoch="state:1"),
    )


def test_evidence_row_carries_identity_without_fact_content() -> None:
    ev_id = "ev:prefix-list-a"
    plan = _prefix_list_fact(entries=((5, "PERMIT", _PREFIX_1),))
    pack = build_context_pack(**_materials((_record(ev_id, plan),)))

    (summary,) = pack.evidence_summary
    assert summary.evidence_id == ev_id
    assert summary.active is True
    assert "fact" not in EvidenceSummary.model_fields
    assert "omitted_fact_items" not in EvidenceSummary.model_fields
    dumped = pack.model_dump(mode="json")
    assert all("fact" not in row for row in dumped["evidence_summary"])
    assert _PREFIX_1 not in pack.model_dump_json()


def test_named_detail_evidence_joins_the_pack() -> None:
    ev_id = "ev:prefix-list-b"
    record = _record(
        ev_id,
        _prefix_list_fact(entries=((5, "PERMIT", _PREFIX_1), (10, "PERMIT", _PREFIX_2))),
        subject_device=_RTR_2,
    )

    without_focus = build_context_pack(**_materials((record,)))
    assert without_focus.evidence_summary == ()

    with_focus = build_context_pack(
        **_materials((record,)),
        focus=ContextPackFocus(evidence_detail_ids=(ev_id,)),
    )
    (summary,) = with_focus.evidence_summary
    assert summary.evidence_id == ev_id


def test_unknown_detail_evidence_raises_contract_violation() -> None:
    record = _record(
        "ev:prefix-list-c", _prefix_list_fact(entries=((5, "PERMIT", _PREFIX_1),))
    )
    with pytest.raises(ContractViolation, match="UNKNOWN_EVIDENCE_DETAIL"):
        build_context_pack(
            **_materials((record,)),
            focus=ContextPackFocus(evidence_detail_ids=("ev:never-observed",)),
        )


def test_detail_request_reads_only_the_committed_ledger() -> None:
    """明细只读已入库记录：不需要任何网络网关。"""
    ev_id = "ev:prefix-list-d"
    record = _record(
        ev_id,
        _prefix_list_fact(entries=((5, "PERMIT", _PREFIX_1),)),
        subject_device=_RTR_2,
    )
    pack = build_context_pack(
        **_materials((record,)),
        focus=ContextPackFocus(evidence_detail_ids=(ev_id,)),
    )
    (summary,) = pack.evidence_summary
    assert summary.observation_id == f"obs:{ev_id}"
    assert summary.coverage.domain == "CE/config/bgp"
