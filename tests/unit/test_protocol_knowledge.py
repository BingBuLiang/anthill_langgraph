"""Protocol vocabulary, interpretation, and capability declaration boundaries."""

from __future__ import annotations

import pytest

from anthill.case.records import (
    CaseRecord,
    DiagnosisGoal,
    ReportedSymptom,
    SymptomType,
    TaskContract,
)
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.entrypoints.interpretation import infer_protocol_domains
from anthill.host.scopes import (
    InvestigationScope,
)
from anthill.knowledge import (
    protocol_acronyms,
    protocol_knowledge_for_text,
    validate_protocol_vocabulary,
)
from anthill.network.capabilities import CapabilityRegistry

#: 旧 `interpretation._PROTOCOL_ACRONYMS` 的完整取值；知识模型必须覆盖它。
_LEGACY_ACRONYMS = {
    "VRRP",
    "BGP",
    "OSPF",
    "ISIS",
    "MPLS",
    "VLAN",
    "VXLAN",
    "NAT",
    "ACL",
    "DHCP",
    "DNS",
    "TCP",
    "UDP",
    "HTTP",
    "HTTPS",
    "SSH",
    "SNMP",
    "LACP",
    "STP",
    "RSTP",
    "BFD",
    "ARP",
    "LLDP",
    "QOS",
    "WAN",
    "LAN",
    "IP",
    "IPV4",
    "IPV6",
    "AS",
    "OS",
    "VM",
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


def test_all_declared_domains_and_normalization():
    assert (
        validate_protocol_vocabulary(
            (
                " BGP ",
                "ospf",
                "vrrp",
                "vlan",
                "l2",
                "mpls",
                "nat",
                "acl",
                "routing-policy",
                "forwarding",
                "tcp-ip",
            )
        )
        == ()
    )
    assert validate_protocol_vocabulary((" bPg ", "BPG")) == ("bpg",)
    assert protocol_knowledge_for_text("双主 链路聚合 地址转换 访问控制 路由策略 转发表") == {
        "vrrp",
        "l2",
        "nat",
        "acl",
        "routing-policy",
        "forwarding",
    }


def test_validate_vocabulary_rejects_unknown_domains() -> None:
    assert validate_protocol_vocabulary(("bgp", "vrrp")) == ()
    assert validate_protocol_vocabulary(("bgp", "ospf", "bpg")) == ("bpg",)
    assert validate_protocol_vocabulary(()) == ()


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


def test_acronym_vocabulary_is_complete() -> None:
    assert protocol_acronyms() == _LEGACY_ACRONYMS


# ---------------------------------------------------------------- scoping 消费


# ------------------------------------------------------------ context pack 消费


def test_context_pack_does_not_inject_knowledge_for_established_domains() -> None:
    from anthill.evidence.epochs import ContextEpochs
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.host.budget import BudgetLedger
    from anthill.host.resources import BudgetResource
    from anthill.topology.pool import TopologyPool
    from anthill.workbench.context_pack import build_context_pack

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
    ledger = InMemoryEvidenceLedger()
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 1})
    pack = build_context_pack(
        case=case,
        scope=scope,
        network_view=TopologyPool(case_id=case.case_id),
        ledger=ledger,
        budget=budget,
        epochs=ContextEpochs(config_epoch="cfg-1", state_epoch="state-1"),
        capabilities=CapabilityRegistry(()),
        budget_stage="INITIALIZATION",
    )
    assert pack.investigation_scope.protocol_domains == ("bgp",)
    assert not {"knowledge_slices", "skill_feedback", "skill_catalog"} & pack.model_dump().keys()


# ------------------------------------------------------------ capabilities 消费


class _ProtocolTypoCapability:
    operation: str = "READ_BOGUS"
    response_model = StrictModel
    evidence_kind: str = "bogus"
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
