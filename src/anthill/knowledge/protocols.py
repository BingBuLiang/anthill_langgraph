r"""L1 结构化协议知识模型：带版本、可校验、可被 L1 各层消费。

**它是什么**

这是一份《协议域知识》的**数据 + 查询 API**，不是新的规则引擎。真值判定、证据
覆盖、授权决策仍全部由既有的 Predicate / Checker / Capability / Policy 组件负责；
本模块用一份**可版本化、可校验**的注册表回答“某个协议域涉及哪些对象、哪些观测
操作、哪些关系类型、被文本证据命中时该往哪个机制方向调查、该补哪条发现需求”。
把这类知识从 prompt 文本搬进可查询的结构，是为了让四条已有的通路（而不是一个新
引擎）都能消费同一份事实：

- ``anthill.case.interpretation``：症状 / 上下文文本 → $\Pi$（文本证据推断协议域）；
- ``anthill.case.scoping_seed``：$\Pi$ 已确立 → 候选机制方向 $\Phi$ + 精确发现需求；
- ``anthill.case.context_pack``：$\Pi$ → 面向辅助 Agent 的结构化协议知识摘要；
- ``anthill.network.capabilities``：能力声明的 `protocol_domains` 词汇表校验。

**纪律**

1. **关键词命中 ≠ 协议事实**：`matching_domains()` 只回答“文本里提到了哪些协议域”，
   这是 $\Pi$ 的一种候选来源；协议域最终仍由 Host 按既有规则核定。
2. **知识 ≠ 断言**：条目里的候选方向、模板、取证线索都不是 TRUE/FALSE，也不会写进
   Evidence；它们只是“值得先看哪里 / 还缺什么上下文 / 可以主动看什么”。
3. **不发明对象类型与操作**：`object_types` / `operations` / `relation_types` 里
   引用的东西必须已经被 `ObjectType` 与能力注册表登记；宁可少列，不列空壳。
4. **版本化**：整份知识表带 `schema_version`，每条协议域条目再带自己的 `version`，
   使“改了协议知识”可以被审计，而不是暗改规则。

**为什么“规则”留在既有引擎里**

协议知识描述“这个协议有哪些语义面”，不描述“怎么判定真值”。判定真值属于
Checker / Predicate；因此本模块不提供任何 `verify(claim) -> TruthValue` 之类入口。
"""

from __future__ import annotations

from collections.abc import Iterable
from re import escape as _esc
from re import search as _search

from pydantic import Field, field_validator, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.case import SymptomType
from anthill.contracts.enums import ObjectType
from anthill.contracts.relations import NetworkRelationType
from anthill.contracts.scopes import CandidateDomain, ContextNeedKind, NeedAnswerTarget

DEFAULT_SCHEMA_VERSION = "protocol-knowledge-v1"
"""知识表 schema 版本；注册表复用该值标记整表的可校验性。

新增字段（keyword 语义、模板形状、取证字段）都要升这个版本；只改具体条目的内容
（增删关键词、改措辞）升该条目的 `version`，不动 schema 版本。
"""


def _mentions(haystack: str, keyword: str) -> bool:
    r"""关键词是否作为独立记号出现；前后只排除字母，不排除数字。

    `vlanif120` 中的 `vlanif` 应当命中，`destination` 中的 `nat` 不应命中。
    语义与既有 `anthill.case.interpretation` 的旧实现完全一致；从协议知识模型
    迁移匹配逻辑时保持这一点，避免文本推断结果漂移。
    """
    pattern = rf"(?<![a-z]){_esc(keyword)}(?![a-z])"
    return _search(pattern, haystack) is not None


class ProtocolNeedTemplate(StrictModel):
    r"""协议域已确立时，为**每台可绑定设备**生成一条精确发现需求的模板。

    **为什么带症状类型**

    同一条“协议域已知”的事实，在不同症状标签下要问的问题不一样：不可达时问
    “路由上下文里的邻居”，会话失败时问“这次失败涉及的邻居”。模板按
    `(symptom_type, protocol)` 匹配，只在与标签一致时生效。

    **边界**

    - 模板不是查询语言：`answer_target` 只能取 `NeedAnswerTarget` 的封闭值；
    - 模板里的 `{device}` 由消费方按可绑定设备逐个填充；没有 `{device}` 的模板
      无法表达“按设备拆开”，因此校验要求必须包含该占位符；
    - 问句必须是可调查的问题，不能把疑似原因写成前提。
    """

    symptom_type: SymptomType
    kind: ContextNeedKind
    answer_target: NeedAnswerTarget | None = None
    question_template: str = Field(min_length=1)
    purpose: str = Field(min_length=1)

    @field_validator("question_template")
    @classmethod
    def _device_placeholder(cls, value: str) -> str:
        if "{device}" not in value:
            raise ValueError("a protocol need template must contain {device}")
        return value


class ForensicLead(StrictModel):
    r"""面向辅助 Agent 的**主动取证**线索：为已确立协议域建议“可以主动看什么”。

    它把“什么材料能缩小方向”显式化，但**不**执行任何判定：`object_types` /
    `relation_types` 只描述与该线索相关的语义面，Agent 可以据此决定是否、如何
    去取证据，而不是由本模型替它下结论。
    """

    question: str = Field(min_length=1)
    object_types: tuple[ObjectType, ...] = ()
    relation_types: tuple[NetworkRelationType, ...] = ()
    rationale: str = Field(min_length=1)


class ProtocolDomainKnowledge(StrictModel):
    r"""一个协议域的结构化知识条目。

    Attributes:
        schema_version: 表 schema 版本（整表一致）。
        domain: 协议域规范标识（e.g. ``"bgp"``）；消费方用它做身份键。
        name: 人类可读名称。
        version: 该条目的语义版本（e.g. ``"v1"``）；内容变化时递增，便于审计。
        description: 该协议域覆盖的语义面。
        keywords: 文本证据匹配用的关键词；决定``matching_domains()`` 是否命中。
        acronyms: 属于本协议域的大写缩写；用于对象线索过滤（``_unique_objects``）。
        object_types: 与该协议域相关的已登记对象类型。
        operations: 与该协议域相关的观测操作名（与能力注册表一致）。
        relation_types: 与该协议域相关的已登记关系类型。
        candidate_domains: 协议域已确立时值得优先调查的机制方向 $\Phi$（方向，不是结论）。
        need_templates: 协议域已确立时的精确发现需求模板。
        forensics: 面向辅助 Agent 的主动取证线索。
        source: 条目来源；用于审计知识是内置还是外部引入。
        notes: 自由文本备注（不参与判定）。
    """

    schema_version: str = DEFAULT_SCHEMA_VERSION
    domain: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    description: str = Field(min_length=1)
    keywords: tuple[str, ...] = ()
    acronyms: tuple[str, ...] = ()
    object_types: tuple[ObjectType, ...] = ()
    operations: tuple[str, ...] = ()
    relation_types: tuple[NetworkRelationType, ...] = ()
    candidate_domains: tuple[tuple[CandidateDomain, str], ...] = ()
    need_templates: tuple[ProtocolNeedTemplate, ...] = ()
    forensics: tuple[ForensicLead, ...] = ()
    source: str = "anthill-builtin"
    notes: str = ""

    @field_validator("domain")
    @classmethod
    def _canonicalize_domain(cls, value: str) -> str:
        canonical = value.strip().casefold()
        if not canonical:
            raise ValueError("domain must not be blank")
        return canonical

    @model_validator(mode="after")
    def _unique(self) -> "ProtocolDomainKnowledge":
        for name, values in (
            ("keywords", self.keywords),
            ("acronyms", self.acronyms),
            ("object_types", self.object_types),
            ("operations", self.operations),
            ("relation_types", self.relation_types),
        ):
            if len(set(values)) != len(values):
                raise ValueError(f"{name} must not repeat a value")
        if len({domain for domain, _ in self.candidate_domains}) != len(
            self.candidate_domains
        ):
            raise ValueError("candidate_domains must not repeat a domain")
        return self


class ProtocolKnowledgeRegistry:
    r"""协议知识的可校验注册表；`register()` 拒绝重复注册同一协议域。"""

    def __init__(self) -> None:
        self._entries: dict[str, ProtocolDomainKnowledge] = {}

    def register(self, entry: ProtocolDomainKnowledge) -> None:
        domain = entry.domain.strip().casefold()
        if not domain:
            raise ValueError("a protocol domain must have a name")
        if domain in self._entries:
            raise ValueError(f"protocol domain already registered: {domain}")
        self._entries[domain] = entry

    def get(self, domain: str) -> ProtocolDomainKnowledge | None:
        return self._entries.get(domain.strip().casefold())

    def known_domains(self) -> frozenset[str]:
        return frozenset(self._entries)

    def schema_version(self) -> str:
        versions = {entry.schema_version for entry in self._entries.values()}
        if len(versions) != 1:
            raise ValueError(
                f"protocol knowledge mixes schema versions: {sorted(versions)}"
            )
        return next(iter(versions))

    def matching_domains(self, text: str) -> frozenset[str]:
        r"""文本证据命中的协议域集合 $\Pi_{\mathrm{text}}$。

        关键词按字母边界匹配（见 `_mentions`）；不把“命中”当成“事实”，只当成
        推断 $\Pi$ 的一类证据。
        """
        haystack = text.casefold()
        return frozenset(
            domain
            for domain, entry in self._entries.items()
            if any(_mentions(haystack, keyword) for keyword in entry.keywords)
        )

    def protocol_acronyms(self) -> frozenset[str]:
        return frozenset(
            acronym for entry in self._entries.values() for acronym in entry.acronyms
        )

    def object_types_for(self, domain: str) -> tuple[ObjectType, ...]:
        entry = self._entries.get(domain.strip().casefold())
        return () if entry is None else entry.object_types

    def operations_for(self, domain: str) -> tuple[str, ...]:
        entry = self._entries.get(domain.strip().casefold())
        return () if entry is None else entry.operations

    def relation_types_for(self, domain: str) -> tuple[NetworkRelationType, ...]:
        entry = self._entries.get(domain.strip().casefold())
        return () if entry is None else entry.relation_types

    def candidate_domains_for(
        self, domain: str
    ) -> tuple[tuple[CandidateDomain, str], ...]:
        r"""协议域已确立时的候选机制方向（$\Phi$ 的种子，不是结论）。"""
        entry = self._entries.get(domain.strip().casefold())
        return () if entry is None else entry.candidate_domains

    def discovery_templates_for(self, domain: str) -> tuple[ProtocolNeedTemplate, ...]:
        r"""协议域已确立时的精确发现需求模板。"""
        entry = self._entries.get(domain.strip().casefold())
        return () if entry is None else entry.need_templates

    def forensics_for(self, domain: str) -> tuple[ForensicLead, ...]:
        entry = self._entries.get(domain.strip().casefold())
        return () if entry is None else entry.forensics

    def knowledge_for_domains(
        self, domains: Iterable[str]
    ) -> tuple[ProtocolDomainKnowledge, ...]:
        r"""按给定顺序返回已登记条目的投影；未登记的协议域被跳过。

        未登记不报错：协议域可以指向模型尚未收录的协议，知识条目的缺失本身是
        一种显式状态（“这条仍然交给 Agent”），而不是“协议不存在”。
        """
        seen: set[str] = set()
        entries: list[ProtocolDomainKnowledge] = []
        for domain in domains:
            canonical = domain.strip().casefold()
            if canonical in seen:
                continue
            seen.add(canonical)
            entry = self._entries.get(canonical)
            if entry is not None:
                entries.append(entry)
        return tuple(entries)

    def validate_vocabulary(self, domains: Iterable[str]) -> tuple[str, ...]:
        r"""返回不在注册表里的协议域集合（规范化后）。

        用于能力装配时校验 `protocol_domains` 声明：声明了知识模型没有收录的协议
        域，要么补知识条目，要么修正声明——不能静默容忍错别字式的“协议”。
        """
        return tuple(
            sorted(
                {
                    domain.strip().casefold()
                    for domain in domains
                    if domain.strip() and domain.strip().casefold() not in self._entries
                }
            )
        )


_REGISTRY = ProtocolKnowledgeRegistry()
"""进程内默认注册表；内置知识在导入时注册。"""


def _bgp_templates() -> tuple[ProtocolNeedTemplate, ...]:
    return (
        ProtocolNeedTemplate(
            symptom_type=SymptomType.REACHABILITY_FAILURE,
            kind=ContextNeedKind.LOGICAL_RELATION,
            answer_target=NeedAnswerTarget.BGP_PEER_LEAD,
            question_template=(
                "Which BGP peers does {device} report as routing context for the "
                "reported unreachability?"
            ),
            purpose=(
                "one named peer turns an unreachability report into a concrete "
                "neighbour object; it does not claim the session is established, that "
                "the peer list is complete, or that this peer explains the symptom"
            ),
        ),
        ProtocolNeedTemplate(
            symptom_type=SymptomType.NEIGHBORSHIP_FAILURE,
            kind=ContextNeedKind.LOGICAL_RELATION,
            answer_target=NeedAnswerTarget.BGP_PEER_LEAD,
            question_template=(
                "Which BGP peers does {device} report, given the reported session "
                "failure or flap?"
            ),
            purpose=(
                "a named peer turns a session-failure report into a concrete neighbour "
                "object; it does not claim the session is established, that the peer "
                "list is complete, or that this peer explains the failure"
            ),
        ),
    )


_BUILTINS: tuple[ProtocolDomainKnowledge, ...] = (
    ProtocolDomainKnowledge(
        domain="bgp",
        name="BGP",
        version="v2",
        description=(
            "Border Gateway Protocol: neighbour sessions, route propagation, import / "
            "export policy and best-path selection into the routing table."
        ),
        keywords=(
            "bgp",
            "ebgp",
            "ibgp",
            "route-advertisement",
            "export-policy",
            "import-policy",
            "route-selection",
            "loc-rib",
            "adj-rib",
        ),
        acronyms=("BGP", "AS"),
        object_types=(
            ObjectType.BGP_PEER,
            ObjectType.BGP_ROUTE,
            ObjectType.IP_ROUTE,
            ObjectType.ROUTING_POLICY,
            ObjectType.ROUTE_MAP_ENTRY,
        ),
        operations=("READ_BGP_PEER_STATUS", "READ_BGP_PEER", "READ_BGP_ROUTE", "READ_IP_ROUTE"),
        relation_types=(
            NetworkRelationType.BGP_PEER_ON_DEVICE,
            NetworkRelationType.BGP_PEER_CONFIGURED,
            NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER,
        ),
        candidate_domains=(
            (
                CandidateDomain.ROUTE_PROPAGATION,
                "bgp is a routing protocol; the symptom may be a gap in how the route "
                "is produced or propagated",
            ),
            (
                CandidateDomain.ROUTING_POLICY,
                "bgp import/export policies can filter a prefix before it reaches the "
                "routing table",
            ),
            (
                CandidateDomain.ROUTE_SELECTION_INSTALLATION,
                "the route may exist in an adj-rib view yet fail best-path selection or "
                "installation into loc-rib",
            ),
        ),
        need_templates=_bgp_templates(),
        forensics=(
            ForensicLead(
                question="Which BGP neighbours does the device currently report, and in "
                "which session state?",
                object_types=(ObjectType.BGP_PEER,),
                relation_types=(NetworkRelationType.BGP_PEER_ON_DEVICE,),
                rationale=(
                    "per-neighbour session state locates the failure at the TCP/FSM "
                    "layer or the remote side, before touching routing. Confirm the "
                    "peer address from this device's peer status before querying its "
                    "corresponding adj-rib. Each endpoint's peer address is the other "
                    "endpoint's session interface IP; correlate endpoints using AS numbers, "
                    "actual interface addresses and network evidence. router_id is only "
                    "a clue, not necessarily an interface address; /30 is not a general "
                    "requirement. If the pairing is uncertain, gather more evidence "
                    "rather than assuming it"
                ),
            ),
            ForensicLead(
                question="Does the RIB contain the expected prefix, in which table view?",
                object_types=(ObjectType.BGP_ROUTE,),
                rationale=(
                    "loc-rib presence versus adj-rib presence separates best-path "
                    "selection / installation from policy filtering"
                ),
            ),
            ForensicLead(
                question="Which route-map stages are bound to the peer facing the "
                "symptom, and what do they match?",
                object_types=(ObjectType.ROUTING_POLICY, ObjectType.ROUTE_MAP_ENTRY),
                relation_types=(NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER,),
                rationale="a policy binding scopes where a prefix could be filtered",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="ospf",
        name="OSPF",
        version="v1",
        description="Open Shortest Path First: an IGP with adjacency, LSA flooding and SPF.",
        keywords=("ospf",),
        acronyms=("OSPF", "ISIS"),
        candidate_domains=(
            (
                CandidateDomain.ROUTE_PROPAGATION,
                "ospf is an IGP; adjacency or LSA-flooding issues land here",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="vrrp",
        name="VRRP",
        version="v1",
        description=(
            "Virtual Router Redundancy Protocol: roles behind a virtual address, "
            "advertised inside an L2 broadcast domain."
        ),
        keywords=("vrrp", "dual-master", "dual master", "virtual router", "双主"),
        acronyms=("VRRP",),
        object_types=(ObjectType.VRRP_INSTANCE, ObjectType.INTERFACE),
        relation_types=(NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,),
        candidate_domains=(
            (
                CandidateDomain.FIRST_HOP_REDUNDANCY,
                "vrrp defines the roles (master/backup) behind a virtual address; role "
                "and state are the direct mechanism",
            ),
            (
                CandidateDomain.L2_CONNECTIVITY,
                "vrrp advertisements travel inside an L2 domain; a split L2 domain can "
                "produce the same symptom without any redundancy misconfiguration",
            ),
        ),
        forensics=(
            ForensicLead(
                question="Which VRRP instances and VRIDs does the device report, and in "
                "which role?",
                object_types=(ObjectType.VRRP_INSTANCE,),
                relation_types=(NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,),
                rationale="instance roles and priority decide who should own the virtual "
                "address",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="vlan",
        name="VLAN",
        version="v1",
        description=(
            "Virtual LAN: membership and trunking that define the L2 broadcast domain "
            "an interface belongs to."
        ),
        keywords=("vlan", "vlanif", "trunk"),
        acronyms=("VLAN", "VXLAN"),
        object_types=(ObjectType.INTERFACE,),
        candidate_domains=(
            (
                CandidateDomain.L2_CONNECTIVITY,
                "vlan membership and trunking define the L2 broadcast domain between "
                "interfaces",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="l2",
        name="L2 connectivity",
        version="v1",
        description=(
            "Layer-2 forwarding controls: spanning tree, link aggregation and the "
            "broadcast domain shared by interfaces."
        ),
        keywords=("stp", "lacp", "eth-trunk", "port-channel", "链路聚合"),
        acronyms=("LACP", "STP", "RSTP", "LLDP"),
        object_types=(ObjectType.INTERFACE,),
        candidate_domains=(
            (
                CandidateDomain.L2_CONNECTIVITY,
                "stp/lacp/eth-trunk govern the L2 topology between interfaces",
            ),
            (
                CandidateDomain.INTERFACE_STATE,
                "a blocked spanning-tree port or a down aggregate link reads as "
                "interface state",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="mpls",
        name="MPLS",
        version="v1",
        description="Multiprotocol Label Switching: label distribution on top of routing.",
        keywords=("mpls", "ldp", "vpnv4"),
        acronyms=("MPLS",),
        candidate_domains=(
            (
                CandidateDomain.ROUTE_PROPAGATION,
                "mpls label distribution rides on routing information propagation",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="nat",
        name="NAT",
        version="v1",
        description="Network Address Translation: address rewriting at the data path.",
        keywords=("nat", "地址转换"),
        acronyms=("NAT",),
    ),
    ProtocolDomainKnowledge(
        domain="acl",
        name="ACL",
        version="v1",
        description="Access Control Lists: traffic filter rules at the data path.",
        keywords=("acl", "访问控制"),
        acronyms=("ACL",),
    ),
    ProtocolDomainKnowledge(
        domain="routing-policy",
        name="Routing policy",
        version="v1",
        description=(
            "Route policies and route maps that filter or modify routes at import / "
            "export."
        ),
        keywords=("route-policy", "route-map", "路由策略"),
        object_types=(ObjectType.ROUTING_POLICY, ObjectType.ROUTE_MAP_ENTRY),
        relation_types=(NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER,),
        candidate_domains=(
            (
                CandidateDomain.ROUTING_POLICY,
                "route-policy / route-map is the routing-policy mechanism layer",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="forwarding",
        name="Forwarding",
        version="v1",
        description="The FIB and data-plane behaviour that carries traffic once selected.",
        keywords=("forwarding", "fib", "转发表"),
        candidate_domains=(
            (
                CandidateDomain.FORWARDING,
                "the forwarding table and data-plane behaviour live here",
            ),
        ),
    ),
    ProtocolDomainKnowledge(
        domain="tcp-ip",
        name="TCP/IP stack",
        version="v1",
        description=(
            "Generic transport/network-layer vocabulary that is not itself a diagnosis "
            "direction. Registered so the acronym vocabulary stays in the knowledge "
            "model instead of prose."
        ),
        keywords=(),
        acronyms=(
            "DHCP",
            "DNS",
            "TCP",
            "UDP",
            "HTTP",
            "HTTPS",
            "SSH",
            "SNMP",
            "BFD",
            "ARP",
            "LLDP",
            "QOS",
            "WAN",
            "LAN",
            "IP",
            "IPV4",
            "IPV6",
            "OS",
            "VM",
        ),
        notes="empty keywords and directions: only provides acronym filtering vocabulary.",
    ),
)

for _entry in _BUILTINS:
    _REGISTRY.register(_entry)


# ---------------------------------------------------------------- module-level API


def register_protocol(entry: ProtocolDomainKnowledge) -> None:
    r"""向默认注册表登记一份协议知识；重复登记同一协议域会抛错。"""
    _REGISTRY.register(entry)


def get_protocol(domain: str) -> ProtocolDomainKnowledge | None:
    return _REGISTRY.get(domain)


def known_domains() -> frozenset[str]:
    return _REGISTRY.known_domains()


def schema_version() -> str:
    return _REGISTRY.schema_version()


def protocol_knowledge_for_text(text: str) -> frozenset[str]:
    r"""文本证据命中的协议域 $\Pi_{\mathrm{text}}$（见 `matching_domains`）。"""
    return _REGISTRY.matching_domains(text)


def protocol_acronyms() -> frozenset[str]:
    return _REGISTRY.protocol_acronyms()


def object_types_for(domain: str) -> tuple[ObjectType, ...]:
    return _REGISTRY.object_types_for(domain)


def operations_for(domain: str) -> tuple[str, ...]:
    return _REGISTRY.operations_for(domain)


def relation_types_for(domain: str) -> tuple[NetworkRelationType, ...]:
    return _REGISTRY.relation_types_for(domain)


def candidate_domains_for(domain: str) -> tuple[tuple[CandidateDomain, str], ...]:
    r"""协议域已确立时的候选机制方向（方向，不是结论）。"""
    return _REGISTRY.candidate_domains_for(domain)


def discovery_templates_for(domain: str) -> tuple[ProtocolNeedTemplate, ...]:
    r"""协议域已确立时的精确发现需求模板。"""
    return _REGISTRY.discovery_templates_for(domain)


def forensics_for(domain: str) -> tuple[ForensicLead, ...]:
    return _REGISTRY.forensics_for(domain)


def knowledge_for_domains(
    domains: Iterable[str],
) -> tuple[ProtocolDomainKnowledge, ...]:
    r"""按给定顺序返回已登记条目的投影；未登记协议域被跳过（记作“无知识”）。"""
    return _REGISTRY.knowledge_for_domains(domains)


def validate_protocol_vocabulary(domains: Iterable[str]) -> tuple[str, ...]:
    r"""返回不在注册表里的协议域（规范化后）；空元组表示词汇表全部已知。"""
    return _REGISTRY.validate_vocabulary(domains)


__all__ = [
    "DEFAULT_SCHEMA_VERSION",
    "ForensicLead",
    "ProtocolDomainKnowledge",
    "ProtocolKnowledgeRegistry",
    "ProtocolNeedTemplate",
    "candidate_domains_for",
    "discovery_templates_for",
    "forensics_for",
    "get_protocol",
    "known_domains",
    "knowledge_for_domains",
    "object_types_for",
    "operations_for",
    "protocol_acronyms",
    "protocol_knowledge_for_text",
    "register_protocol",
    "relation_types_for",
    "schema_version",
    "validate_protocol_vocabulary",
]
