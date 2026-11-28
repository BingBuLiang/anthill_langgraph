r"""P1：结构化协议知识模型及其四个消费点。

这些测试钉住：

1. **可版本化、可校验**：整表 schema 版本一致；拼错协议名会被
   `validate_protocol_vocabulary` 拒绝；重复注册同一协议域会失败；
2. **文本推断等价迁移**：`protocol_knowledge_for_text` 保持旧 `_DOMAIN_KEYWORDS`
   的边界匹配语义（`nat` 不命中 `destination`，`vlanif120` 命中 `vlanif`）；
3. **acronym 词汇表完整**：协议大写的并集仍是旧 `_PROTOCOL_ACRONYMS`，
   对象线索过滤行为不漂移；
4. **四个消费点真的用上了**：
   - `interpretation.infer_protocol_domains` 由知识模型供给；
   - `scoping_seed` 在协议域已确立时用知识中的候选方向与发现模板；
   - `context_pack` 把已确立协议域投影成辅助 Agent 可用的结构化知识；
   - `capabilities.CapabilityRegistry` 校验能力声明的协议域词汇表。
"""

from __future__ import annotations

import pytest

from anthill.case.interpretation import infer_protocol_domains
from anthill.case.scoping_seed import seed_initial_scoping
from anthill.contracts.base import StrictModel
from anthill.contracts.case import (
    CaseRecord,
    DiagnosisGoal,
    ReportedContextItem,
    ReportedContextKind,
    ReportedSymptom,
    SymptomType,
    TaskContract,
)
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.contracts.relations import NetworkRelationType
from anthill.contracts.scopes import (
    CandidateDomain,
    ContextNeedKind,
    InvestigationScope,
    NeedAnswerTarget,
    ScopePrior,
    ScopeReadiness,
)
from anthill.knowledge import (
    ProtocolDomainKnowledge,
    ProtocolNeedTemplate,
    candidate_domains_for,
    discovery_templates_for,
    get_protocol,
    known_domains,
    knowledge_for_domains,
    object_types_for,
    operations_for,
    protocol_acronyms,
    protocol_knowledge_for_text,
    relation_types_for,
    register_protocol,
    schema_version,
    validate_protocol_vocabulary,
)
from anthill.network.capabilities import CapabilityRegistry

#: 旧 `interpretation._PROTOCOL_ACRONYMS` 的完整取值；知识模型必须覆盖它。
_LEGACY_ACRONYMS = {
    "VRRP", "BGP", "OSPF", "ISIS", "MPLS", "VLAN", "VXLAN", "NAT", "ACL",
    "DHCP", "DNS", "TCP", "UDP", "HTTP", "HTTPS", "SSH", "SNMP", "LACP",
    "STP", "RSTP", "BFD", "ARP", "LLDP", "QOS", "WAN", "LAN", "IP", "IPV4",
    "IPV6", "AS", "OS", "VM",
}


def _task(description: str, *, hints: tuple[str, ...] = ("CE",)) -> TaskContract:
    return TaskContract(
        question=description,
        goal=DiagnosisGoal(
            symptoms=(
                ReportedSymptom(
                    symptom_id="symptom-1",
                    description=description,
                    object_hints=hints,
                    symptom_type=SymptomType.REACHABILITY_FAILURE,
                ),
            )
        ),
        readable_devices=frozenset({"CE"}),
        scope_seeds=hints,
    )


# ---------------------------------------------------------------- 版本 / 校验


def test_schema_version_is_single_and_stable() -> None:
    assert schema_version() == "protocol-knowledge-v1"
    for domain in known_domains():
        assert get_protocol(domain) is not None
        assert get_protocol(domain).schema_version == schema_version()


def test_every_builtin_domain_carries_a_version_and_description() -> None:
    for domain in known_domains():
        entry = get_protocol(domain)
        assert entry.version.strip()
        assert entry.description.strip()


def test_registering_a_duplicate_domain_fails() -> None:
    with pytest.raises(ValueError, match="already registered"):
        register_protocol(
            ProtocolDomainKnowledge(
                domain="bgp",
                name="BGP",
                version="v2",
                description="duplicate attempt",
            )
        )


def test_validate_vocabulary_rejects_unknown_domains() -> None:
    assert validate_protocol_vocabulary(("bgp", "vrrp")) == ()
    assert validate_protocol_vocabulary(("bgp", "ospf", "bpg")) == ("bpg",)
    assert validate_protocol_vocabulary(()) == ()


def test_unknown_domains_are_skipped_not_invented_in_projection() -> None:
    projected = knowledge_for_domains(("bgp", "not-a-real-protocol"))
    assert [entry.domain for entry in projected] == ["bgp"]


# --------------------------------------------------------------- 文本推断等价


def test_matching_preserves_word_boundary_semantics() -> None:
    assert protocol_knowledge_for_text("Destination 10.9.9.9 is unreachable.") == frozenset()
    # `nat` 不命中 `destination`（desti-nat-ion）。
    assert "nat" not in protocol_knowledge_for_text("the destination is unreachable")
    # `vlanif120` 仍通过 `vlanif` 命中。
    assert "vlan" in protocol_knowledge_for_text("Vlanif120 is down")
    # 大小写不敏感。
    assert protocol_knowledge_for_text("the BGP session flapped") == frozenset({"bgp"})


def test_keywords_are_consumed_by_interpretation() -> None:
    task = _task("Destination 10.9.9.9 is unreachable from CE.")
    goal = task.goal
    assert infer_protocol_domains(goal=goal, reported_context=()) == frozenset()


def test_bgp_domain_exposes_its_semantic_surface() -> None:
    assert ObjectType.BGP_PEER in object_types_for("bgp")
    assert ObjectType.BGP_ROUTE in object_types_for("bgp")
    assert "READ_BGP_PEER_STATUS" in operations_for("bgp")
    assert "READ_BGP_PEER" in operations_for("bgp")
    assert NetworkRelationType.BGP_PEER_ON_DEVICE in relation_types_for("bgp")
    assert NetworkRelationType.BGP_PEER_CONFIGURED in relation_types_for("bgp")


def test_acronym_vocabulary_is_complete() -> None:
    assert protocol_acronyms() == _LEGACY_ACRONYMS


# ---------------------------------------------------------------- scoping 消费


def test_bgp_directions_and_templates_come_from_knowledge() -> None:
    directions = candidate_domains_for("bgp")
    assert CandidateDomain.ROUTE_PROPAGATION in {domain for domain, _ in directions}
    assert CandidateDomain.ROUTING_POLICY in {domain for domain, _ in directions}
    assert all(rationale.strip() for _, rationale in directions)

    templates = discovery_templates_for("bgp")
    assert len(templates) == 2
    assert all(template.kind is ContextNeedKind.LOGICAL_RELATION for template in templates)
    assert all(
        template.answer_target is NeedAnswerTarget.BGP_PEER_LEAD
        for template in templates
    )
    assert {template.symptom_type for template in templates} == {
        SymptomType.REACHABILITY_FAILURE,
        SymptomType.NEIGHBORSHIP_FAILURE,
    }


def test_template_requires_a_per_device_placeholder() -> None:
    with pytest.raises(Exception):
        ProtocolNeedTemplate(
            symptom_type=SymptomType.REACHABILITY_FAILURE,
            kind=ContextNeedKind.LOGICAL_RELATION,
            answer_target=NeedAnswerTarget.BGP_PEER_LEAD,
            question_template="Which peers are relevant?",
            purpose="missing device placeholder",
        )


def test_accepted_bgp_domain_seeds_backed_by_knowledge() -> None:
    task = _task("Destination 10.9.9.9 is unreachable from CE.")
    seeded = seed_initial_scoping(task, accepted_protocol_domains=("bgp",))
    assert seeded is not None
    # 协议知识携带的方向进入设备级候选方向集合。
    assert {
        proposal.domain for proposal in seeded.candidate_domains
    } >= {CandidateDomain.ROUTE_PROPAGATION, CandidateDomain.ROUTING_POLICY}
    # 知识模板产生一条精确的邻居发现需求（按设备填充）。
    leads = [
        proposal
        for proposal in seeded.context_need_proposals
        if proposal.answer_target is NeedAnswerTarget.BGP_PEER_LEAD
    ]
    assert len(leads) == 1
    assert "CE" in leads[0].question
    # 播种仍然不给设备、协议域与故障归因。
    assert seeded.protocol_domains == ()
    assert seeded.observation_targets == ()


def test_neighborship_with_bgp_domain_seeds_a_peer_lead() -> None:
    task = TaskContract(
        question="The BGP session on CE towards ISP keeps flapping.",
        goal=DiagnosisGoal(
            symptoms=(
                ReportedSymptom(
                    symptom_id="symptom-1",
                    description="The BGP session on CE towards ISP keeps flapping.",
                    object_hints=("CE",),
                    symptom_type=SymptomType.NEIGHBORSHIP_FAILURE,
                ),
            )
        ),
        readable_devices=frozenset({"CE"}),
        scope_seeds=("CE",),
    )
    seeded = seed_initial_scoping(task, accepted_protocol_domains=("bgp",))
    assert seeded is not None
    leads = [
        proposal
        for proposal in seeded.context_need_proposals
        if proposal.answer_target is NeedAnswerTarget.BGP_PEER_LEAD
    ]
    assert len(leads) == 1
    assert "session-failure" in leads[0].question or "failure" in leads[0].purpose


# ------------------------------------------------------------ context pack 消费


def test_context_pack_exposes_knowledge_for_established_domains() -> None:
    from anthill.case.context import initial_case_context
    from anthill.case.context_pack import build_context_pack
    from anthill.case.budget import BudgetLedger
    from anthill.contracts.context_pack import ContextEpochs
    from anthill.contracts.enums import BudgetResource
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.network.context import initial_network_context

    case = CaseRecord(
        case_id="case:knowledge",
        task=_task("Destination 10.9.9.9 is unreachable from CE."),
    )
    scope = InvestigationScope(
        scope_id="scope:knowledge:0",
        case_id="case:knowledge",
        revision=0,
        observation_targets=frozenset({"CE"}),
        protocol_domains=frozenset({"bgp"}),
    )
    context = initial_case_context(case_id=case.case_id, scope=scope)
    ledger = InMemoryEvidenceLedger()
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 1})
    pack = build_context_pack(
        case=case,
        scope=scope,
        context=context,
        network_view=initial_network_context(case.case_id),
        ledger=ledger,
        budget=budget,
        epochs=ContextEpochs(config_epoch="cfg-1", state_epoch="state-1"),
        discovery=None,
        capabilities=CapabilityRegistry(()),
        budget_stage="DISCOVERY",
    )
    assert len(pack.protocol_knowledge) == 1
    knowledge = pack.protocol_knowledge[0]
    assert knowledge.domain == "bgp"
    assert knowledge.version == "v2"
    assert "READ_BGP_PEER_STATUS" in knowledge.operations
    guidance = " ".join(lead.rationale for lead in knowledge.forensic_leads)
    assert "this device's peer status before querying its corresponding adj-rib" in guidance
    assert "Each endpoint's peer address is the other endpoint's session interface IP" in guidance
    assert "AS numbers, actual interface addresses and network evidence" in guidance
    assert "router_id is only a clue, not necessarily an interface address" in guidance
    assert "/30 is not a general requirement" in guidance
    assert "If the pairing is uncertain, gather more evidence" in guidance
    assert any(lead.question for lead in knowledge.forensic_leads)
    # 未登记协议域不伪造条目。
    assert all(p.domain != "not-a-protocol" for p in pack.protocol_knowledge)


# ------------------------------------------------------------ capabilities 消费


class _ProtocolTypoCapability:
    operation: str = "READ_BOGUS"
    response_model = StrictModel
    evidence_kind: str = "bogus"
    discovery_intents = frozenset()
    protocol_domains = frozenset({"bogus-bgp"})
    required_parameters: tuple[str, ...] = ("device",)
    parser_version = "bogus/1"
    semantic_model_version = "bogus/1"

    def validate_request(self, request) -> None: ...
    def interpret_payload(self, request, payload): ...


def test_capability_registry_rejects_unregistered_protocol_domains() -> None:
    with pytest.raises(ContractViolation, match="bogus-bgp"):
        CapabilityRegistry([_ProtocolTypoCapability()])


def test_capability_config_domain_is_not_a_protocol_and_is_allowed() -> None:
    # `config` 是设备功能面，不属于协议知识模型；单独的放行不构成协议词汇声明。
    assert validate_protocol_vocabulary(("config",)) == ("config",)
