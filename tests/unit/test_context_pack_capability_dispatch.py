r"""T06：ContextPack 的证据摘要必须由能力分派，Case 层不认协议。

本文件的核心是**验收条件**：写一个仓库里真实存在的能力都没有的
`_FakeLinkCapability`，只要它实现了 `ReadCapability.summarize_fact`，
`build_context_pack` 就能给出正确摘要——`case/context_pack.py` 一行都不用改。

配套钉住两类退化路径：

1. 证据没有能力指纹（字段引入前的旧记录）→ 不猜字段，只保留类型/主体/来源/引用；
2. 指纹指向注册表里已经没有的操作 → 同上，而不是拿一个碰巧注册的能力去解释。

以及一条反向约束：**裁剪不改变相关性**。条目被 `limit` 裁掉，不代表这条证据
与目标无关，因此 `match_tokens` 必须完整。
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import Field

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import ContextEpochs, ContextPack, ContextPackFocus
from anthill.contracts.discovery import DiscoveryIntent
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    READ_BGP_ROUTE,
    BgpPeerStatusCapability,
    BgpRouteCapability,
    CapabilityReadResult,
    CapabilityRegistry,
    FactSummary,
)
from anthill.network.context import initial_network_context

_CASE = "case:t06"
_EPOCHS = ContextEpochs(config_epoch="config:1", state_epoch="state:1")
_OBSERVED_AT = datetime(2026, 3, 4, tzinfo=UTC)


class _LinkState(StrictModel):
    """假能力的结果 Schema；摘要测试不解释载荷，只需要一个合法形状。"""

    link: str
    members: list[str] = Field(default_factory=list)


class _FakeLinkCapability:
    r"""仓库里没有任何真实协议叫这个——它的存在就是为了证明“新增协议不用改 Case 层”。

    `fact` 的键（`link` / `members` / `raw_output`）与 BGP 的能力完全不同，
    Case 层也不该知道这些键。它只需要调用本能力的 `summarize_fact`。
    """

    operation: ClassVar[str] = "READ_LINK_MEMBERSHIP"
    response_model: ClassVar[type[StrictModel]] = _LinkState
    evidence_kind: ClassVar[str] = "link-membership"
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"l2"})
    required_parameters: ClassVar[tuple[str, ...]] = ("link",)
    parser_version = "fake-link/1"
    semantic_model_version = None

    def validate_request(self, request: ReadRequest) -> None:
        if request.operation != self.operation:
            raise ContractViolation("wrong operation")

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        raise NotImplementedError("this capability only exercises summary dispatch")

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        fields: dict[str, Any] = {}
        link = fact.get("link")
        if isinstance(link, str):
            fields["link"] = link
        raw = fact.get("members")
        members = [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []
        # 相关的成员排在前面；与 BGP 邻居摘要的排序规则不同，这正是“规则属于能力”的体现。
        ordered = sorted(members, key=lambda item: item.casefold() not in relevant)
        visible: list[str] = ordered[:limit]
        if members:
            fields["members"] = visible
        return FactSummary(
            fields=fields,
            omitted=len(members) - len(visible),
            match_tokens=tuple(members),
        )


def _record(
    evidence_id: str,
    subject: list[str],
    fact: dict[str, Any],
    *,
    capability: str | None,
) -> EvidenceRecord:
    key = json.dumps(subject, separators=(",", ":"))
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=f"observation:{evidence_id}",
        case_id=_CASE,
        subject_key=key,
        fact=fact,
        coverage=Coverage(
            domain=key,
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=_OBSERVED_AT),
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability=capability,
        parser_version="fake-link/1",
    )


def _materials(
    records: tuple[EvidenceRecord, ...], capabilities: CapabilityRegistry
) -> dict[str, Any]:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    return dict(
        case=CaseRecord(
            case_id=_CASE,
            task=TaskContract(
                question="Why is CE's uplink down?",
                goal=DiagnosisGoal.single_symptom("uplink lost", object_hints=("CE",)),
                readable_devices=frozenset({"CE"}),
            ),
        ),
        scope=InvestigationScope(
            scope_id=f"scope:{_CASE}:1",
            case_id=_CASE,
            revision=1,
            observation_targets=frozenset({"CE"}),
        ),
        context=CaseContext(case_id=_CASE),
        network_view=initial_network_context(_CASE),
        ledger=ledger,
        capabilities=capabilities,
        budget=BudgetLedger({BudgetResource.NETWORK_READ: 4}),
        budget_stage="DISCOVERY",
        epochs=_EPOCHS,
    )


def test_a_new_capability_gets_its_own_summary_without_touching_the_case_layer() -> None:
    pack = build_context_pack(
        **_materials(
            (
                _record(
                    "ev:link",
                    ["LINK", "CE", "lag1"],
                    {
                        "link": "lag1",
                        "members": ["port2", "port1", "port3"],
                        "raw_output": "private command transcript",
                    },
                    capability=_FakeLinkCapability.operation,
                ),
            ),
            CapabilityRegistry([_FakeLinkCapability()]),
        )
    )

    (summary,) = pack.evidence_summary
    assert summary.fact == {"link": "lag1", "members": ["port2", "port1", "port3"]}
    assert summary.omitted_fact_items == 0
    # 只展示能力声明的字段：原始回显既没进 `fact`，也没进整个 Pack。
    assert "raw_output" not in summary.fact
    assert "private command transcript" not in pack.model_dump_json()
    # 摘要结构仍可跨进程往返，说明它是规范化模型而不是临时字典。
    assert ContextPack.model_validate_json(pack.model_dump_json()) == pack


def test_a_capability_summary_respects_the_item_limit_and_still_counts_what_it_dropped() -> None:
    pack = build_context_pack(
        **_materials(
            (
                _record(
                    "ev:link",
                    ["LINK", "CE", "lag1"],
                    {"link": "lag1", "members": ["port1", "port2", "port3"]},
                    capability=_FakeLinkCapability.operation,
                ),
            ),
            CapabilityRegistry([_FakeLinkCapability()]),
        ),
        focus=ContextPackFocus(max_items=2),
    )

    (summary,) = pack.evidence_summary
    assert summary.fact["members"] == ["port1", "port2"]
    # 少显示一条就必须说出来，不能让读者以为这就是全部。
    assert summary.omitted_fact_items == 1


def test_relevance_matching_is_declared_by_the_capability_not_guessed_from_the_subject() -> None:
    materials = _materials(
        (
            _record(
                "ev:link",
                ["LINK", "CE", "lag1"],
                {"link": "lag1", "members": ["port1", "port2", "port3"]},
                capability=_FakeLinkCapability.operation,
            ),
        ),
        CapabilityRegistry([_FakeLinkCapability()]),
    )
    # `port3` 不在主体键里，只出现在能力声明的 `match_tokens` 中。
    pack = build_context_pack(
        **materials, focus=ContextPackFocus(object_hints=("port3",), max_items=1)
    )

    (summary,) = pack.evidence_summary
    assert summary.evidence_id == "ev:link"
    # 条目上限为 1，但相关成员被排到最前；裁剪不改变“这条证据相关”的判断。
    assert summary.fact["members"] == ["port3"]
    assert summary.omitted_fact_items == 2


def test_evidence_without_a_capability_fingerprint_falls_back_instead_of_guessing() -> None:
    # 旧记录：`fact` 有字段，但没人声明怎么解释它。
    legacy = _record(
        "ev:legacy",
        ["LINK", "CE", "lag1"],
        {"link": "lag1", "members": ["port1"], "raw_output": "private command transcript"},
        capability=None,
    )
    pack = build_context_pack(
        **_materials((legacy,), CapabilityRegistry([_FakeLinkCapability()]))
    )

    (summary,) = pack.evidence_summary
    # 不猜字段：一条都不展示，但如实说明有多少条没展示。
    assert summary.fact == {}
    assert summary.omitted_fact_items == len(legacy.fact)
    # 不依赖协议的溯源信息必须保留。
    assert summary.subject_key == legacy.subject_key
    assert summary.origin is EvidenceOrigin.OBSERVED_STATE
    assert summary.coverage == legacy.coverage
    assert "private command transcript" not in pack.model_dump_json()


def test_a_fingerprint_pointing_at_a_deregistered_capability_does_not_borrow_another() -> None:
    record = _record(
        "ev:orphan",
        ["LINK", "CE", "lag1"],
        {"link": "lag1", "members": ["port1", "port2"]},
        capability="READ_LINK_MEMBERSHIP",
    )
    # 注册表里只剩 BGP：绝不能因为“有个能力也认得 peers/members”就拿来解释。
    pack = build_context_pack(
        **_materials(
            (record,),
            CapabilityRegistry(
                [
                    BgpRouteCapability(
                        parser_version="frr/1", semantic_model_version="frr/1"
                    ),
                    BgpPeerStatusCapability(
                        parser_version="frr/1", semantic_model_version="frr/1"
                    ),
                ]
            ),
        )
    )

    (summary,) = pack.evidence_summary
    assert summary.fact == {}
    assert summary.omitted_fact_items == len(record.fact)


def test_bgp_summaries_have_no_branch_left_in_the_case_layer() -> None:
    route = _record(
        "ev:route",
        ["BGP_ROUTE", "CE", "default", "ipv4", "loc_rib", "192.0.2.0/24"],
        {"prefix": "192.0.2.0/24", "present": True, "raw_output": "private transcript"},
        capability=READ_BGP_ROUTE,
    )
    peers = _record(
        "ev:peers",
        ["BGP_PEER", "CE", "default", "ipv4"],
        {
            "peer_count": 1,
            "router_id": "192.0.2.254",
            "local_as": 65000,
            "peers": [{"peer": "192.0.2.1", "remote_as": 65001, "state": "Established"}],
            "raw_output": "private transcript",
        },
        capability=READ_BGP_PEER_STATUS,
    )
    pack = build_context_pack(
        **_materials(
            (route, peers),
            CapabilityRegistry(
                [
                    BgpRouteCapability(parser_version="frr/1", semantic_model_version="frr/1"),
                    BgpPeerStatusCapability(
                        parser_version="frr/1", semantic_model_version="frr/1"
                    ),
                ]
            ),
        )
    )

    by_id = {item.evidence_id: item.fact for item in pack.evidence_summary}
    assert by_id["ev:route"] == {"prefix": "192.0.2.0/24", "present": True}
    assert by_id["ev:peers"] == {
        "peer_count": 1,
        "router_id": "192.0.2.254",
        "local_as": 65000,
        "peers": [{"peer": "192.0.2.1", "remote_as": 65001, "state": "Established"}],
    }
    assert "private transcript" not in pack.model_dump_json()


def test_peer_summary_keeps_every_peer_as_a_match_token_even_when_trimmed() -> None:
    capability = BgpPeerStatusCapability(
        parser_version="frr/1", semantic_model_version="frr/1"
    )
    fact = {
        "peer_count": 3,
        "peers": [
            {"peer": "192.0.2.1", "remote_as": 65001, "state": "Established"},
            {"peer": "192.0.2.9", "remote_as": 65002, "state": "Idle"},
            {"peer": "192.0.2.2", "remote_as": 65003, "state": "Established"},
        ],
    }

    summary = capability.summarize_fact(fact, limit=1, relevant={"192.0.2.9"})

    assert summary.fields["peers"] == [
        {"peer": "192.0.2.9", "remote_as": 65002, "state": "Idle"}
    ]
    assert summary.omitted == 2
    # 被裁掉不代表无关：三个对端都必须是完整匹配标识。
    assert summary.match_tokens == ("192.0.2.1", "192.0.2.9", "192.0.2.2")
