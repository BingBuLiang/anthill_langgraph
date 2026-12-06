r"""L4-P0 验收：证据投影必须把“决策字段”带进 ContextPack，且裁剪必须诚实。

**缺陷背景（真实 manual8 运行）**：`DeviceConfigCapability.summarize_fact`
旧实现只投影了切片事实的身份键，把决定结论的字段悄悄丢掉——

- `route_map_sequence` 丢掉了 `action`（DENY）、被引用的 `match` 前缀列表名、
  以及 `policy_sequences` 全貌；
- `prefix_list` 丢掉了全部 `entries` 明细；

同时把 `omitted_fact_items` 报成 0，掩盖“这里还有没显示的东西”。最终轮
（revision 5）只能写出 *"Remaining uncertainty: the exact match clause/prefix-list
entry at sequence 5"*，正是这条投影缺陷的直接后果。本文件把修复后的行为钉死。

**固定内容**

1. 四种配置切片事实的投影各自保留关键字段：
   - `route_map_sequence` → `route_map`/`sequence`/`action`/`match_kind`/
     `match_name`/`policy_sequences`；
   - `prefix_list` → `name` + `entries`（sequence/action/prefix）；
   - `bgp_peer` → `peer`/`remote_as`；
   - `peer_policy_binding` → `peer`/`policy`/`direction`。
2. 列表按 `limit` 裁剪时 `omitted` 如实计数（裁剪诚实，不许悄悄丢）。
3. `match_tokens` **不随裁剪而删**：被引用前缀列表名与每个 entry 的前缀始终
   完整保留——条目被裁掉不代表这条证据与目标无关。
4. 反向约束：`action`（PERMIT/DENY）、`sequence`、`remote_as`、
   `normalization_complete`、`match_kind` 是**语义字段，不是相关性标识**，
   不进入 `match_tokens`。
5. 未知 `kind`、缺失 `match`、畸形 entry → 安全降级：不伪造字段、不抛异常、
   不把原始载荷塞进展示字段。
6. ContextPack 按需明细（`ContextPackFocus.evidence_detail_ids`，P0-2）：
   命中已入库证据时投影完整明细且 `detail_requested=True`；引用未知
   evidence_id 时显式 `ContractViolation`——明细请求绝不触发网络读取。

**负向约束**：所有断言不依赖真实设备名/策略/IP。fixture 用中性占位值
（`"rtr-1"`/`"POL-1"`/`"198.51.100.0/24"`），并用参数化 fixture 证明投影
行为对设备/地址取值变化不变（不硬编码）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.case.orchestration.diagnosis import _approved_turn_detail_evidence_ids
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import ContextEpochs, ContextPackFocus
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import InvestigationScope
from anthill.diagnosis.general_diagnosis.supervisor import Hypothesis
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import (
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    READ_DEVICE_CONFIG,
    CapabilityRegistry,
    DeviceConfigCapability,
)
from anthill.network.context import initial_network_context

# --------------------------------------------------------------------------- #
# 中性占位 fixture：不绑定真实拓扑（负向约束：不硬编码设备/策略/IP）。
# --------------------------------------------------------------------------- #

_RTR = "rtr-1"            # 设备（中性占位，非真实 CA 拓扑名）
_RTR_2 = "rtr-2"
_PL = "PL-eth1"           # 前缀列表（中性占位）
_PL_2 = "PL-upstream"
_RM = "IMPORT-POL"        # route-map（中性占位）
_PREFIX_1 = "198.51.100.0/24"   # TEST-NET-2 段，非真实用户前缀
_PREFIX_2 = "203.0.113.0/24"    # TEST-NET-3 段
_PEER = "192.0.2.99"            # 文档地址段
_AS = 64512                     # 私有 AS


def _cap() -> DeviceConfigCapability:
    return DeviceConfigCapability(
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
    )


def _route_map_fact(
    *,
    action: str = "DENY",
    sequence: int = 5,
    match_name: str | None = _PL,
    policy_sequences: tuple[int, ...] = (5, 10, 20),
    device: str = _RTR,
) -> dict[str, Any]:
    return {
        "kind": "route_map_sequence",
        "device": device,
        "route_map": _RM,
        "sequence": sequence,
        "policy_sequences": sorted(policy_sequences),
        "action": action,
        "match": (
            {"kind": "PREFIX_LIST_REF", "name": match_name}
            if match_name is not None
            else None
        ),
        "vrf": "default",
        "afi_safi": "ipv4",
        "stage": "bgp_import",
        "normalization_complete": True,
        "unsupported_features": [],
        "platform_version": "frr/8.4",
    }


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


# --------------------------------------------------------------------------- #
# A. DeviceConfigCapability.summarize_fact —— 投影保留决策字段
# --------------------------------------------------------------------------- #


def test_route_map_sequence_projects_action_match_and_policy_sequences() -> None:
    summary = _cap().summarize_fact(_route_map_fact(), limit=12)

    assert summary.fields["kind"] == "route_map_sequence"
    assert summary.fields["route_map"] == _RM
    assert summary.fields["sequence"] == 5
    # 决策字段：DENY 与它引用的前缀列表名必须投影出来。
    assert summary.fields["action"] == "DENY"
    assert summary.fields["match_kind"] == "PREFIX_LIST_REF"
    assert summary.fields["match_name"] == _PL
    # 策略全貌（sequence 集合）。
    assert summary.fields["policy_sequences"] == [5, 10, 20]
    assert summary.omitted == 0


def test_permit_route_map_keeps_action_in_projection() -> None:
    summary = _cap().summarize_fact(
        _route_map_fact(action="PERMIT", sequence=10), limit=12
    )
    assert summary.fields["action"] == "PERMIT"


def test_prefix_list_projects_name_and_entries() -> None:
    summary = _cap().summarize_fact(
        _prefix_list_fact(
            entries=((5, "PERMIT", _PREFIX_1), (10, "DENY", _PREFIX_2))
        ),
        limit=12,
    )
    assert summary.fields["kind"] == "prefix_list"
    assert summary.fields["name"] == _PL
    assert summary.fields["entries"] == [
        {"sequence": 5, "action": "PERMIT", "prefix": _PREFIX_1},
        {"sequence": 10, "action": "DENY", "prefix": _PREFIX_2},
    ]
    assert summary.omitted == 0


def test_bgp_peer_projects_peer_and_remote_as() -> None:
    fact = {
        "kind": "bgp_peer",
        "device": _RTR,
        "peer": _PEER,
        "remote_as": _AS,
        "vrf": "default",
        "afi_safi": "ipv4",
        "normalization_complete": True,
    }
    summary = _cap().summarize_fact(fact, limit=12)
    assert summary.fields["peer"] == _PEER
    assert summary.fields["remote_as"] == _AS
    assert summary.omitted == 0


def test_peer_policy_binding_projects_binding_keys() -> None:
    fact = {
        "kind": "peer_policy_binding",
        "device": _RTR,
        "peer": _PEER,
        "policy": _RM,
        "direction": "in",
        "vrf": "default",
        "afi_safi": "ipv4",
        "normalization_complete": True,
    }
    summary = _cap().summarize_fact(fact, limit=12)
    assert summary.fields["peer"] == _PEER
    assert summary.fields["policy"] == _RM
    assert summary.fields["direction"] == "in"
    assert summary.omitted == 0


# --------------------------------------------------------------------------- #
# B. 裁剪诚实：limit 会把列表裁掉，但 omitted 必须如实计数
# --------------------------------------------------------------------------- #


def test_policy_sequences_clipping_counts_omitted_honestly() -> None:
    # limit=1：只显示一条序号，其余必须如实计数为 omitted。
    summary = _cap().summarize_fact(_route_map_fact(), limit=1)
    assert summary.fields["policy_sequences"] == [5]
    assert summary.omitted == 2


def test_prefix_entries_clipping_counts_omitted_honestly() -> None:
    summary = _cap().summarize_fact(
        _prefix_list_fact(
            entries=(
                (5, "PERMIT", _PREFIX_1),
                (10, "PERMIT", _PREFIX_2),
                (15, "PERMIT", "198.51.100.128/25"),
            )
        ),
        limit=2,
    )
    assert len(summary.fields["entries"]) == 2
    assert summary.omitted == 1


def test_zero_limit_still_counts_every_dropped_entry() -> None:
    # limit=0：一条也不显示，但“这里有 2 条没显示”必须说出来。
    summary = _cap().summarize_fact(
        _prefix_list_fact(
            entries=((5, "PERMIT", _PREFIX_1), (10, "PERMIT", _PREFIX_2))
        ),
        limit=0,
    )
    assert summary.fields["entries"] == []
    assert summary.omitted == 2


def test_relevant_prefix_entries_sorted_first_before_clipping() -> None:
    # 目标前缀相关条目排最前：limit 裁剪优先留相关的，裁剪不改相关性判断。
    summary = _cap().summarize_fact(
        _prefix_list_fact(
            entries=((5, "PERMIT", _PREFIX_1), (10, "PERMIT", _PREFIX_2))
        ),
        limit=1,
        relevant={_PREFIX_2},
    )
    assert summary.fields["entries"] == [
        {"sequence": 10, "action": "PERMIT", "prefix": _PREFIX_2}
    ]
    # 相关条目在显式区，但被裁掉的那条仍然如实计数。
    assert summary.omitted == 1


# --------------------------------------------------------------------------- #
# C. match_tokens 完整且不随裁剪而删
# --------------------------------------------------------------------------- #


def test_prefix_list_match_tokens_complete_even_when_clipped() -> None:
    summary = _cap().summarize_fact(
        _prefix_list_fact(
            entries=((5, "PERMIT", _PREFIX_1), (10, "PERMIT", _PREFIX_2))
        ),
        limit=1,
    )
    # 展示只留 1 条，但匹配标识保留列表名与全部前缀。
    assert _PREFIX_2 in summary.match_tokens
    assert _PREFIX_1 in summary.match_tokens
    assert _PL in summary.match_tokens


def test_route_map_match_tokens_referenced_prefix_list_and_identity() -> None:
    summary = _cap().summarize_fact(_route_map_fact(), limit=0)
    # 被引用前缀列表名必须在匹配标识里（即使展示被裁到 0）。
    assert _PL in summary.match_tokens
    # 身份链：类型/设备/vrf/afi/safi/route-map 名。
    assert "route_map_sequence" in summary.match_tokens
    assert _RTR in summary.match_tokens
    assert _RM in summary.match_tokens


def test_semantic_fields_do_not_pollute_match_tokens() -> None:
    """反向约束：PERMIT/DENY、序号、match_kind 是真实值，不是相关性标识。"""
    summary = _cap().summarize_fact(
        _route_map_fact(action="DENY", sequence=5), limit=12
    )
    assert "DENY" not in summary.match_tokens
    assert "PERMIT" not in summary.match_tokens
    assert "PREFIX_LIST_REF" not in summary.match_tokens
    # 数值/布尔字段本就不是字符串标识。
    assert not any(isinstance(token, (int, bool)) for token in summary.match_tokens)


# --------------------------------------------------------------------------- #
# D. 未知形状 / 缺失 / 畸形输入 → 安全降级，不伪造
# --------------------------------------------------------------------------- #


def test_unknown_kind_yields_safe_minimal_summary() -> None:
    fact = {"kind": "as-yet-unregistered", "device": _RTR, "opaque": {"a": 1}}
    summary = _cap().summarize_fact(fact, limit=12)
    # 不抛异常；保留身份，不把未知载荷当展示字段。
    assert summary.fields["kind"] == "as-yet-unregistered"
    assert summary.fields["device"] == _RTR
    assert "opaque" not in summary.fields
    assert summary.omitted == 0


def test_missing_match_does_not_fabricate_match_name() -> None:
    summary = _cap().summarize_fact(_route_map_fact(match_name=None), limit=12)
    assert "match_name" not in summary.fields
    assert "match_kind" not in summary.fields
    # 不因缺 match 而丢弃其它决策字段。
    assert summary.fields["action"] == "DENY"


def test_malformed_entries_are_skipped_not_crashed() -> None:
    fact = _prefix_list_fact(
        entries=((5, "PERMIT", _PREFIX_1), (10, "PERMIT", _PREFIX_2))
    )
    fact["entries"].append({"sequence": 15, "action": "PERMIT"})  # 缺 prefix
    fact["entries"].append({"sequence": "bad", "action": "PERMIT", "prefix": _PREFIX_1})
    fact["entries"].append("not-a-dict")
    summary = _cap().summarize_fact(fact, limit=12)
    # 只投影形状合法的条目，未展示的畸形条目不必计入 omitted（它们是坏数据）。
    assert summary.fields["entries"] == [
        {"sequence": 5, "action": "PERMIT", "prefix": _PREFIX_1},
        {"sequence": 10, "action": "PERMIT", "prefix": _PREFIX_2},
    ]


@pytest.mark.parametrize(
    ("device", "peer", "prefix"),
    [
        (_RTR, _PEER, _PREFIX_1),
        (_RTR_2, "203.0.113.9", "203.0.113.0/24"),  # 换一台设备/对端/前缀
    ],
)
def test_projection_is_invariant_to_device_and_address_values(
    device: str, peer: str, prefix: str
) -> None:
    """负向约束：投影结构不绑死任何真实设备/策略/IP——换值行为不变。"""
    cap = _cap()
    rm = cap.summarize_fact(
        _route_map_fact(device=device), limit=0, relevant={prefix}
    )
    assert rm.fields["route_map"] == _RM
    assert rm.fields["action"] == "DENY"
    pl = cap.summarize_fact(
        _prefix_list_fact(
            entries=((5, "PERMIT", prefix),),
            device=device,
        ),
        limit=0,
    )
    assert pl.fields["name"] == _PL
    assert prefix in pl.match_tokens
    bp = cap.summarize_fact(
        {
            "kind": "bgp_peer",
            "device": device,
            "peer": peer,
            "remote_as": _AS,
            "vrf": "default",
            "afi_safi": "ipv4",
        },
        limit=12,
    )
    assert bp.fields["peer"] == peer


# --------------------------------------------------------------------------- #
# E. ContextPack 按需明细（P0-2 evidence_detail_ids）
# --------------------------------------------------------------------------- #
_CASE = "case:l4p0"
_OBSERVED_AT = datetime(2026, 11, 26, tzinfo=UTC)


def _record(evidence_id: str, fact: dict[str, Any]) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=f"obs:{evidence_id}",
        case_id=_CASE,
        subject_key=f'["PREFIX_LIST","{_RTR}","{fact.get("name", "unknown")}"]',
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
        context=CaseContext(case_id=_CASE),
        network_view=initial_network_context(_CASE),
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


def test_evidence_detail_request_projects_full_entries() -> None:
    ev_id = "ev:prefix-list-a"
    record = _record(
        ev_id,
        _prefix_list_fact(
            entries=(
                (5, "PERMIT", _PREFIX_1),
                (10, "PERMIT", _PREFIX_2),
                (15, "PERMIT", "198.51.100.128/25"),
            )
        ),
    )
    # 默认 max_items=2，本来会裁掉一条 entry；指名要明细后应完整可见。
    pack = build_context_pack(
        **_materials((record,)),
        focus=ContextPackFocus(evidence_detail_ids=(ev_id,), max_items=2),
    )
    (summary,) = pack.evidence_summary
    assert summary.detail_requested is True
    assert len(summary.fact["entries"]) == 3
    assert summary.omitted_fact_items == 0


def test_without_detail_request_flag_stays_false_and_clips() -> None:
    ev_id = "ev:prefix-list-b"
    record = _record(
        ev_id,
        _prefix_list_fact(
            entries=(
                (5, "PERMIT", _PREFIX_1),
                (10, "PERMIT", _PREFIX_2),
                (15, "PERMIT", "198.51.100.128/25"),
            )
        ),
    )
    pack = build_context_pack(
        **_materials((record,)),
        focus=ContextPackFocus(max_items=2),
    )
    (summary,) = pack.evidence_summary
    assert summary.detail_requested is False
    assert len(summary.fact["entries"]) == 2
    assert summary.omitted_fact_items == 1


def test_evidence_detail_unknown_id_raises_contract_violation() -> None:
    ev_id = "ev:prefix-list-c"
    record = _record(ev_id, _prefix_list_fact(entries=((5, "PERMIT", _PREFIX_1),)))
    with pytest.raises(ContractViolation, match="UNKNOWN_EVIDENCE_DETAIL"):
        build_context_pack(
            **_materials((record,)),
            focus=ContextPackFocus(evidence_detail_ids=("ev:never-observed",)),
        )


def test_evidence_detail_only_reads_committed_ledger() -> None:
    """明细只读已入库记录：不需要任何网络网关，仅凭 InMemoryEvidenceLedger
    就能投影完整条目——结构上保证明细请求不会触发新的网络读取。"""
    ev_id = "ev:prefix-list-d"
    record = _record(
        ev_id,
        _prefix_list_fact(
            entries=((5, "PERMIT", _PREFIX_1), (10, "PERMIT", _PREFIX_2))
        ),
    )
    pack = build_context_pack(
        **_materials((record,)),
        focus=ContextPackFocus(evidence_detail_ids=(ev_id,)),
    )
    (summary,) = pack.evidence_summary
    assert summary.detail_requested is True
    assert [e["prefix"] for e in summary.fact["entries"]] == [_PREFIX_1, _PREFIX_2]


# --------------------------------------------------------------------------- #
# F. 宿主侧按需明细来源：_approved_turn_detail_evidence_ids
# --------------------------------------------------------------------------- #


def _claim() -> AtomicClaim:
    return AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": _RTR, "peer": _PEER, "vrf": "default"},
        ),
        scope=ClaimScope(device=_RTR),
    )


def _finding(finding_id: str, evidence_refs: list[str]) -> VerificationFinding:
    return VerificationFinding(
        finding_id=finding_id,
        claim_id=f"claim:{finding_id}",
        evaluation=EvaluationContext(
            config_epoch="config:2", state_epoch="state:2", checker_model_version="ctx-1"
        ),
        predicate_truth=TruthValue.TRUE,
        assertion_truth=TruthValue.TRUE,
        evidence_refs=evidence_refs,
        checker_version="ctx-1",
    )


def _pairs(*findings: VerificationFinding) -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
    return tuple((_claim(), finding) for finding in findings)


def test_approved_turn_detail_evidence_maps_finding_refs_to_evidence_ids() -> None:
    approved = SimpleNamespace(
        hypotheses=(
            Hypothesis(
                ref="H1",
                mechanism="import policy drops the route",
                rationale="seq 5 matches the target prefix",
                supports=({"meaning": "Policy analysis", "basis_ids": ("f:route-map", "f:missing")},),
            ),
            Hypothesis(
                ref="H2",
                mechanism="peer binding applies the policy",
                rationale="binding in references FROM policy",
                supports=({"meaning": "Policy analysis", "basis_ids": ("f:binding",)},),
            ),
        )
    )
    pairs = _pairs(
        _finding("f:route-map", ["ev:seq5", "ev:prefix-list"]),
        _finding("f:binding", ["ev:binding"]),
    )
    # f:missing 未入库 → 被忽略；只投影已入库 finding 的证据，且排序稳定。
    assert _approved_turn_detail_evidence_ids(approved, pairs) == (
        "ev:binding",
        "ev:prefix-list",
        "ev:seq5",
    )


def test_approved_turn_detail_evidence_empty_without_approved_turn() -> None:
    assert _approved_turn_detail_evidence_ids(None, _pairs()) == ()


def test_approved_turn_detail_evidence_ignores_undeclared_findings() -> None:
    approved = SimpleNamespace(
        hypotheses=(
            Hypothesis(
                ref="H1",
                mechanism="m",
                rationale="r",
                supports=({"meaning": "Policy analysis", "basis_ids": ("f:never-recorded",)},),
            ),
        )
    )
    # hypothesis 引用任何已入库 finding 都没有的 id → 空投影，不伪造。
    assert (
        _approved_turn_detail_evidence_ids(
            approved, _pairs(_finding("f:real", ["ev:real"]))
        )
        == ()
    )
