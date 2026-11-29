r"""证据需求契约（Evidence Requirement Contract，$\Gamma$）。

本模块实现设计文档 4.4 节定义的证据需求解析：

\[
\Gamma(p,\chi,\mathcal E)
\rightarrow\operatorname{EvidenceRequirementPlan}.
\]

它回答的是：

- 如果决定验证命题 $p$，哪些证据条件能够支持基础谓词为 TRUE；
- 哪些条件能够支持基础谓词为 FALSE；
- 当前已有证据能满足哪些单个条件；
- 还缺什么，以及有哪些受支持的只读查询候选。

它**不**回答：

- 该 Claim 是否值得验证；
- 是否必须补齐计划中的所有 Need；
- 查询是否已获授权、预算是否足够；
- 最终 Finding 的真值（包括四值聚合与正反证据冲突）。

**与相邻组件的职责边界**

- `ObjectSchemaRegistry`（$\mathcal S_O$）校验对象身份与 Claim Scope；
- `PredicateRegistry`（$\mathcal S_P$）校验谓词适用性与参数 Schema；
- `CapabilityRegistry`（$\mathcal C_t$）声明系统可执行的只读查询能力；
- 本模块把三者连接成需求计划；
- Checker 仍负责联合证据适用性、正反依据计算与最终 Truth。

**当前实现范围**

首个版本内置 `EXISTS(BGP_ROUTE)` 与 `EQUALS(BGP_PEER)` 两类需求规则。
$\Gamma$ 通过 `RequirementRuleRegistry` 按“对象身份 + 谓词参数类型”分派，
新增协议或谓词可以注册独立规则，无需修改 `EvidenceRequirementResolver`。
但每条规则仍需显式声明其证据语义；新增 Parser 或 Capability 不会自动
获得对应的需求契约。
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from typing import Any, ClassVar, Literal, Protocol, cast

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import (
    AssertionPolarity,
    NegativeProofStatus,
    PredicateName,
)
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.contracts.network import ReadRequest, ReadScope, bgp_route_selection
from anthill.contracts.scopes import InvestigationTarget
from anthill.evidence.applicability import config_facts_can_be_combined
from anthill.network.capabilities import (
    CONFIG_SEMANTIC_MODEL_VERSION,
    READ_DEVICE_CONFIG,
    READ_VRRP_STATUS,
    BgpPeerReadCapability,
    BgpRouteCapability,
    CapabilityRegistry,
    DeviceConfigCapability,
    IpRouteCapability,
    VrrpStatusCapability,
)
from anthill.network.frr import CONFIG_PARSER_VERSION, VRRP_PARSER_VERSION
from anthill.verification.args import (
    CompareArgs,
    EqualsArgs,
    ExistsArgs,
    InSetArgs,
    PolicyEvaluatesToArgs,
    PredicateArgs,
    RelationExistsArgs,
)
from anthill.verification.checkers.policy import (
    policy_config_fragment_applies,
    policy_sequences_complete,
)
from anthill.verification.extended_support import binding_support, vrrp_priority
from anthill.verification.facts import PEER_EQUALS_ATTRIBUTES
from anthill.verification.objects import (
    BgpPeerIdentity,
    BgpRouteIdentity,
    IpRouteIdentity,
    ObjectIdentity,
    ObjectSchemaRegistry,
    RoutingPolicyIdentity,
    VrrpInstanceIdentity,
    default_route_query_semantics,
)
from anthill.verification.peer_support import PeerAttributeSupport, read_peer_attribute
from anthill.verification.predicates import PredicateRegistry, PredicateSpec, build_first_registry
from anthill.verification.route_support import ip_route_support, route_support


class RequirementRole(StrEnum):
    r"""证据需求在计划中的角色。

    - `MANDATORY`：特定检查不可缺少的身份、模型或语义前提；
    - `ALTERNATIVE`：不同查询/证据方案可以满足同一种验证需要；
    - `CONDITIONAL`：仅特定证明方向或进一步分析才需要的材料；
    - `OPTIONAL`：对当前判断有帮助、但不属于当前方向最小充分条件的材料；
    - `UNRESOLVED_BINDING`：必须先补齐前置上下文或对象绑定，才能确定
      后续应该查询哪个对象。

    **当前实现范围**

    内置路由规则使用 `MANDATORY` 与 `UNRESOLVED_BINDING`。
    同一需求上的查询替代路径由 `query_options` 的共同 `need_ids` 表达。

    **不能混同的事**

    - `MANDATORY` 不是“必须全部满足才能生成 Finding”；它表示该条件是
      某个证明方向不可缺少的前提。
    - `OPTIONAL` 不是“低置信度证据”；它只表示该材料不影响当前方向的
      最小充分条件。
    - `ALTERNATIVE` 不是“多个独立证据同时累加”；它表示可替代路径。
    """

    MANDATORY = "MANDATORY"
    ALTERNATIVE = "ALTERNATIVE"
    CONDITIONAL = "CONDITIONAL"
    OPTIONAL = "OPTIONAL"
    UNRESOLVED_BINDING = "UNRESOLVED_BINDING"


class EvidenceNeed(StrictModel):
    r"""计划中的一条证据需求（Need），描述某个证明条件所需的材料。

    形式化表示为：

    \[
    n=(\mathrm{nid},\rho,k,r,D),
    \]

    其中：

    - $\mathrm{nid}$ 是计划内稳定的需求标识 `need_id`；
    - $\rho$ 是需求角色 `role`；
    - $k$ 是需求类别 `evidence_kind`；
    - $r$ 是人类可读的原因 `reason`；
    - $D$ 是前置需求标识集合 `depends_on`。

    **不变量与语义**

    1. **是条件，不是证据**：`EvidenceNeed` 说明“需要什么材料才能支持某个
       证明方向”，不是 `EvidenceRecord`，也不是 `EvidenceRef`。
    2. **标识只在计划内稳定**：`need_id` 不是 `evidence_id`、`observation_id`
       或 `claim_id`，不能跨计划冒充稳定身份。
    3. **类别由 $\Gamma$ 定义**：`evidence_kind` 是需求解析器使用的受控词汇，
       不是 `EvidenceRecord` 的字段；具体值由协议需求插件声明。
    4. **依赖不是来源谱系**：`depends_on` 表示必须先补齐的前置需求，
       不是证据的 `observation_id` Lineage。
    5. **非空**：`need_id`、`evidence_kind` 与 `reason` 都必须非空。

    **当前实现边界**

    需求标识及依赖由 EvidenceRequirementPlan 在所属计划内校验。
    """

    need_id: str = Field(min_length=1)
    role: RequirementRole
    evidence_kind: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    activation: Literal["TRUE", "FALSE", "UNKNOWN"] | None = None
    alternative_group: str | None = Field(default=None, min_length=1)


class EvidenceQueryOption(StrictModel):
    r"""一个可能满足若干需求的受支持只读查询候选。

    形式化表示为：

    \[
    q=(\mathrm{op},d,\sigma,a,N),
    \]

    其中：

    - $\mathrm{op}$ 是已注册的只读操作标识 `operation`；
    - $d$ 是目标设备 `device`；
    - $\sigma$ 是 VRF、AFI/SAFI 与表作用域 `scope`；
    - $a$ 是操作参数 `args`；
    - $N$ 是该查询可能满足的需求标识集合 `need_ids`。

    **关键语义**

    1. **候选不是请求**：本对象没有 `request_id`、`case_id`、授权结论或
       预算信息，也没有被执行。调用方仍需构造 `ReadRequest`，再经过
       `ReadPermissionPolicy`、`CapabilityRegistry.validate_request` 与
       Gateway 门禁。
    2. **参数由 Operation Schema 解释**：`args` 与 `ReadRequest.args` 保持
       同一开放字典类型，以允许协议自定义结构化参数；其具体键与值域由
       对应能力的 Schema 校验，不能由本模型猜测。
    3. **一条查询可以服务多个需求**：例如精确前缀路由查询的结果可能是
       正向见证，也可能是闭域缺失证明，因此同一查询可同时列入
       `witness` 与 `absence` 的 `need_ids`。
    4. **多个候选可以是替代关系**：若多个 `EvidenceQueryOption` 的
       `need_ids` 有交集，它们构成该需求上的查询级替代路径；本模型不强制
       只能选择一个。
    5. **候选不是证据**：提出查询候选不代表查询成功，更不代表任何需求已满足。

    **当前实现边界**

    模型不校验 `operation` 是否已在某个 `CapabilityRegistry` 中注册，也不
    校验 `need_ids` 是否引用同一计划中的需求；调用方必须保证这些引用一致。
    """

    operation: str = Field(min_length=1)
    device: str = Field(min_length=1)
    scope: ReadScope
    args: dict[str, Any] = Field(default_factory=dict)
    claim_target: InvestigationTarget | None = None
    need_ids: list[str] = Field(min_length=1)


class EvidenceRequirementPlan(StrictModel):
    r"""一次 $\Gamma(p,\chi,\mathcal E)$ 解析得到的需求计划。

    形式化表示为：

    \[
    \pi=(\mathcal N^{+},\mathcal N^{-},\mathcal S,\mathcal M,\mathcal Q,r,u),
    \]

    其中：

    - $\mathcal N^{+}$ 是支持基础谓词为 TRUE 的需求集合
      `positive_proof_needs`；
    - $\mathcal N^{-}$ 是支持基础谓词为 FALSE 的需求集合
      `negative_proof_needs`；
    - $\mathcal S$ 是“需求标识 $\mapsto$ 可用证据标识”的单个条件满足映射
      `satisfied_needs`；
    - $\mathcal M$ 是当前值得处理的缺口集合 `missing_needs`；
    - $\mathcal Q$ 是只读查询候选集合 `query_options`；
    - $r$ 是无法继续或某方向受阻的说明 `unresolved_reason`；
    - $u$ 表示该需求契约是否尚未实现 `unimplemented`。

    **关键语义**

    1. **正反方向指基础谓词，不是断言极性**：

       \[
       \mathcal N^{+}\text{ 支持 }v_{\mathrm{predicate}}=\mathrm{TRUE},
       \qquad
       \mathcal N^{-}\text{ 支持 }v_{\mathrm{predicate}}=\mathrm{FALSE}.
       \]

       若 Atomic Claim 的 `polarity = NEGATIVE`，则正向见证反而反驳完整
       断言，闭域缺失才支持它。调用方必须结合原 Claim 的极性解释计划，
       不能把 `positive_proof_needs` 直接当成“支持该断言”的材料。
       `assertion_support_needs(polarity)` / `assertion_refute_needs(polarity)`
       是这条解释的唯一入口：它们只读派生，不新增字段，也不改变取证顺序。

    2. **`satisfied_needs` 只表示单个条件被满足**：它不表示这些证据彼此
       兼容，也不表示正反依据已经聚合。不同 Epoch、不同对象或同一回显
       的多个片段是否可联合使用，仍由 Checker/Verifier 判断。

    3. **`missing_needs` 不是未满足需求的全集**：若某个证明方向已经有可用
       证据，计划可以不再要求补齐另一方向，以避免 Over-Verification；
       此时 `missing_needs` 可能为空，尽管另一方向的需求仍未满足。该方向
       仍保留在 `positive_proof_needs` / `negative_proof_needs` 中，供
       Checker 判断是否需要继续取证。

    4. **计划不是 Finding**：本对象不携带 `Truth`，不做四值聚合，也不
       声称 Claim 已被证实或反驳。

    5. **计划不授权、不执行**：`query_options` 只是候选；授权、预算、
       Schema 复检与执行仍由后续 Runtime/Gateway 完成。

    6. **未实现标记不是 Finding**：`unimplemented = True` 表示该规则只有
       需求占位语义，当前运行时没有完整的证据 Schema/Checker，调用方不得
       据此生成确认或反驳结论。

    **当前实现边界**

    - 不校验 `satisfied_needs` 的键、`query_options.need_ids` 与
      `depends_on` 是否全部引用本计划声明的需求；
    - `satisfied_needs` 只保存 `evidence_id`，完整 `EvidenceRef` 与内容
      由 Ledger 解析；
    - 不携带 Claim 身份或 $\chi$ 的副本；调用方应保留原
      `AtomicClaim` 与 `EvaluationContext`，以便正确解释极性、时间与版本。
    """

    # TODO(plan-contract): 计划不携带 AtomicClaim 身份或 assertion polarity，也不在
    # 模型层校验 need_id 唯一性、depends_on 引用和 query_options 引用。
    # 不携带极性**不是遗漏**：谓词级需求与极性无关，断言级的支持 / 反驳由
    # `assertion_support_needs(polarity)` / `assertion_refute_needs(polarity)` 派生，
    # 调用方从 `RequirementResolution.claim.polarity` 取极性即可。
    # `missing_needs` 只表示“当前值得处理的缺口”，不是未满足需求的全集。
    # 计划目前只在单次 resolve 调用内消费；若未来需要持久化或跨组件传递，
    # 应先补齐这些字段与一致性校验，避免把“基础谓词 TRUE/FALSE”误读为
    # “断言极性 TRUE/FALSE”。本轮先保留注释，不改变现有契约。
    positive_proof_needs: list[EvidenceNeed] = Field(default_factory=list)
    negative_proof_needs: list[EvidenceNeed] = Field(default_factory=list)
    satisfied_needs: dict[str, list[str]] = Field(default_factory=dict)
    missing_needs: list[EvidenceNeed] = Field(default_factory=list)
    query_options: list[EvidenceQueryOption] = Field(default_factory=list)
    unresolved_reason: str | None = None
    unimplemented: bool = False

    @model_validator(mode="after")
    def validate_references(self) -> "EvidenceRequirementPlan":
        self._check_references()
        return self

    def _check_references(self) -> dict[str, EvidenceNeed]:
        needs: dict[str, EvidenceNeed] = {}
        for group in (self.positive_proof_needs, self.negative_proof_needs, self.missing_needs):
            seen: set[str] = set()
            for need in group:
                if need.need_id in seen or (need.need_id in needs and needs[need.need_id] != need):
                    raise ValueError(f"duplicate need_id: {need.need_id}")
                seen.add(need.need_id)
                needs[need.need_id] = need
        for need in needs.values():
            if need.activation is not None and need.role is not RequirementRole.CONDITIONAL:
                raise ValueError("activation is only valid on a conditional need")
            if need.alternative_group and need.role is not RequirementRole.ALTERNATIVE:
                raise ValueError("only alternative needs may join a proof group")
            if need.need_id in need.depends_on:
                raise ValueError(f"self dependency: {need.need_id}")
            if not set(need.depends_on) <= needs.keys():
                raise ValueError(f"unknown dependency for {need.need_id}")
        try:
            dependencies = {key: need.depends_on for key, need in needs.items()}
            tuple(TopologicalSorter(dependencies).static_order())
        except CycleError as exc:
            raise ValueError("evidence need dependency cycle") from exc
        declarations = {need.need_id for need in (
            *self.positive_proof_needs, *self.negative_proof_needs,
        )}
        for key, refs in self.satisfied_needs.items():
            if key not in declarations or not refs or any(not ref.strip() for ref in refs):
                raise ValueError(f"invalid satisfied_needs reference: {key}")
            if needs[key].activation in ("FALSE", "UNKNOWN"):
                raise ValueError(f"inactive or unresolved need {key} cannot be satisfied")
            if not set(needs[key].depends_on) <= self.satisfied_needs.keys():
                raise ValueError(f"satisfied need {key} has an unmet dependency")
        for option in self.query_options:
            if not set(option.need_ids) <= needs.keys():
                raise ValueError("query option references an unknown need")
        if self.unimplemented and (self.query_options or self.satisfied_needs):
            raise ValueError("unimplemented requirement cannot execute or be satisfied")
        return needs

    def assertion_support_needs(
        self, polarity: AssertionPolarity
    ) -> tuple[EvidenceNeed, ...]:
        r"""支持这条**断言**成立的证据需求。

        \[
        \operatorname{Support}(p)=
        \begin{cases}
        \mathcal N^{+}, & \operatorname{pol}(p)=\mathrm{POSITIVE},\\
        \mathcal N^{-}, & \operatorname{pol}(p)=\mathrm{NEGATIVE}.
        \end{cases}
        \]

        负极性断言 `NOT EXISTS(route)` 由“路由不存在”的闭域证明支持，而不是由
        一条正向见证支持。极性本身不在计划里：它属于 Claim，调用方应传
        `RequirementResolution.claim.polarity`，避免出现第二份可修改的真相。

        Args:
            polarity: 原始 Claim 的断言极性。

        Returns:
            只读元组；元素仍是谓词级需求本身，不复制、不改写。
        """
        if polarity is AssertionPolarity.NEGATIVE:
            return tuple(self.negative_proof_needs)
        return tuple(self.positive_proof_needs)

    def assertion_refute_needs(
        self, polarity: AssertionPolarity
    ) -> tuple[EvidenceNeed, ...]:
        r"""反驳这条**断言**（即使其不成立）的证据需求；与支持方向互补。

        \[
        \operatorname{Refute}(p)=\operatorname{Support}(p^{\neg}).
        \]

        两个方向都可能结束一次验证：拿到正向见证即可判定负极性断言为假，拿到
        闭域负向证明即可判定它为真。因此**极性不改变取证顺序**，只改变标签：
        谁先取得充分证据，由现有上下文、能力可用性与成本决定。

        Args:
            polarity: 原始 Claim 的断言极性。

        Returns:
            只读元组；元素仍是谓词级需求本身，不复制、不改写。
        """
        if polarity is AssertionPolarity.NEGATIVE:
            return tuple(self.positive_proof_needs)
        return tuple(self.negative_proof_needs)

    @property
    def unmet_needs(self) -> tuple[EvidenceNeed, ...]:
        """Expose unsatisfied declared conditions, including deferred proof directions."""
        needs = {
            need.need_id: need
            for need in (
                *self.positive_proof_needs,
                *self.negative_proof_needs,
                *self.missing_needs,
            )
        }
        return tuple(
            need for key, need in needs.items()
            if not self.satisfied_needs.get(key) and need.activation != "FALSE"
        )

    @property
    def has_proof_inputs(self) -> bool:
        """At least one proof direction has its planned inputs. The Checker still decides."""
        for direction in (self.positive_proof_needs, self.negative_proof_needs):
            conditions = [
                need for need in direction
                if need.role is not RequirementRole.OPTIONAL and need.activation != "FALSE"
            ]
            groups: dict[str, set[str]] = {}
            required: set[str] = set()
            for need in conditions:
                if need.alternative_group is not None:
                    groups.setdefault(need.alternative_group, set()).add(need.need_id)
                else:
                    required.add(need.need_id)
            if (
                conditions and required <= self.satisfied_needs.keys()
                and all(group & self.satisfied_needs.keys() for group in groups.values())
            ):
                return True
        return False

    def ready_for_acquisition(
        self, available_refs: set[str] | None = None
    ) -> "EvidenceRequirementPlan":
        """Keep authorized candidates eligible for currently unsatisfied needs."""
        needs = self._check_references()
        satisfied: dict[str, list[str]] = {}
        ordered = TopologicalSorter({key: need.depends_on for key, need in needs.items()})
        for key in ordered.static_order():
            refs = self.satisfied_needs.get(key)
            if (
                refs and (available_refs is None or set(refs) <= available_refs)
                and set(needs[key].depends_on) <= satisfied.keys()
            ):
                satisfied[key] = refs
        completed_groups = {
            needs[key].alternative_group for key in satisfied if needs[key].alternative_group
        }
        missing = [
            need for need in self.missing_needs
            if need.need_id not in satisfied and need.activation != "FALSE"
            and need.role is not RequirementRole.OPTIONAL
            and need.alternative_group not in completed_groups
        ]
        ready_ids = {
            need.need_id for need in missing
            if need.activation != "UNKNOWN" and set(need.depends_on) <= satisfied.keys()
        }
        options = []
        for option in self.query_options:
            need_ids = [need_id for need_id in option.need_ids if need_id in ready_ids]
            if need_ids:
                options.append(option.model_copy(update={"need_ids": need_ids}))
        return self.model_copy(update={
            "satisfied_needs": satisfied, "missing_needs": missing, "query_options": options,
        })


@dataclass(frozen=True, slots=True)
class RequirementResolution:
    r"""一次需求规则解析的输入快照。

    该对象把“已校验的 Claim/对象/参数”和“当前可用能力与证据”绑定在一起，
    使规则不必重复执行对象/谓词校验，也避免规则直接读取 Resolver 的私有字段。

    Attributes:
        claim: 原始 Atomic Claim；规则可据此判断谓词类型，但不得修改它。
        subject: 已通过 Object Schema 校验的对象身份。
        args: 已通过 Predicate Schema 校验的参数模型。
        evaluation: 本次验证上下文 $\chi$。
        case_id: 当前 Case 标识。
        evidence: 已物化为元组的可复用证据，避免一次性迭代器被重复消费。
        parser_version: 目标解析器版本约束。
        capabilities: 当前已注册只读能力。
    """

    claim: AtomicClaim
    subject: ObjectIdentity
    args: PredicateArgs
    evaluation: EvaluationContext
    case_id: str
    evidence: tuple[EvidenceRecord, ...]
    parser_version: str | None
    capabilities: CapabilityRegistry


class RequirementRule(Protocol):
    r"""证据需求规则（$\Gamma$ 的单个可注册插件）。

    规则负责一类“对象身份 + 谓词”的证据语义。新增协议或谓词时，实现本协议
    并注册到 `RequirementRuleRegistry` 即可，不需要修改通用 Resolver。

    **不变量**

    1. `rule_id` 非空且在注册表内唯一；
    2. `supports` 只做纯匹配，不产生副作用；
    3. `resolve` 只读，不执行 I/O，不生成 Finding；
    4. 规则必须区分“已满足的单条件”和“仍需处理的缺口”。
    """

    rule_id: ClassVar[str]

    def supports(self, claim: AtomicClaim, subject: ObjectIdentity, args: PredicateArgs) -> bool:
        r"""判断本规则是否负责该 Claim 的证据需求解析。"""
        ...

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        r"""解析并返回证据需求计划。"""
        ...


class MissingRequirementRule(ContractViolation):
    """A valid claim has no installed evidence requirement rule."""


class RequirementRuleRegistry:
    r"""可注册的 $\Gamma$ 规则表。

    注册表按插入顺序尝试规则；首个 `supports` 返回 `True` 的规则获胜。
    顺序显式且确定，避免多个规则同时匹配时依赖隐式聚合。

    **不变量**

    1. 规则标识非空且唯一；
    2. 注册不执行规则，也不修改规则对象；
    3. 无规则匹配时抛出 `ContractViolation`，不能静默返回空计划。
    """

    def __init__(self, rules: Iterable[RequirementRule] = ()) -> None:
        self._rules: dict[str, RequirementRule] = {}
        for rule in rules:
            self.register(rule)

    def register(self, rule: RequirementRule) -> None:
        r"""注册一条需求规则。

        Args:
            rule: 实现 `RequirementRule` 协议的规则对象。

        Raises:
            ContractViolation: 规则标识为空或与已注册规则重复时。
        """
        rule_id = rule.rule_id
        if not rule_id:
            raise ContractViolation("requirement rule ID must be non-empty")
        if rule_id in self._rules:
            raise ContractViolation(f"duplicate requirement rule: {rule_id}")
        self._rules[rule_id] = rule

    @property
    def rule_ids(self) -> frozenset[str]:
        r"""已注册规则标识的只读快照。"""
        return frozenset(self._rules)

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        r"""按注册顺序把解析请求交给首个匹配的规则。

        Args:
            request: 已完成对象/谓词校验的解析快照。

        Returns:
            匹配规则生成的需求计划。

        Raises:
            ContractViolation: 没有任何规则声明负责该对象/谓词组合时。
        """
        for rule in self._rules.values():
            if rule.supports(request.claim, request.subject, request.args):
                plan = rule.resolve(request)
                available_refs = {
                    record.evidence_id for record in request.evidence
                    if record.case_id == request.case_id
                }
                if any(set(refs) - available_refs for refs in plan.satisfied_needs.values()):
                    raise ContractViolation(
                        "requirement plan satisfied by evidence outside its input"
                    )
                return plan.ready_for_acquisition()
        raise MissingRequirementRule(
            f"no evidence requirement contract for {request.claim.predicate.value}"
        )


class BgpRouteRequirementRule:
    r"""`EXISTS(BGP_ROUTE)` 的 BGP Loc-RIB 证据需求规则。"""

    rule_id: ClassVar[str] = "bgp-route.exists.v1"

    def supports(self, claim: AtomicClaim, subject: ObjectIdentity, args: PredicateArgs) -> bool:
        r"""仅匹配 `EXISTS` + `BgpRouteIdentity` + `ExistsArgs`。"""
        return (
            claim.predicate is PredicateName.EXISTS
            and isinstance(subject, BgpRouteIdentity)
            and isinstance(args, ExistsArgs)
        )

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        r"""把已校验的路由存在性 Claim 交给路由需求解析。"""
        return self._resolve_route(
            cast(BgpRouteIdentity, request.subject),
            cast(ExistsArgs, request.args),
            request.evaluation,
            request.case_id,
            request.evidence,
            request.parser_version,
            request.capabilities,
        )

    def _resolve_route(
        self,
        subject: BgpRouteIdentity,
        args: ExistsArgs,
        evaluation: EvaluationContext,
        case_id: str,
        evidence: Iterable[EvidenceRecord],
        parser_version: str | None,
        capabilities: CapabilityRegistry,
    ) -> EvidenceRequirementPlan:
        r"""解析 `EXISTS(BGP_ROUTE, selection=...)` 的正反证明条件。

        **正向见证**

        在适用范围内发现任意一条明确匹配的记录即可；不要求
        `Coverage.completeness = COMPLETE`。部分覆盖中的明确命中仍可构成
        存在性命题的有效正向见证。

        **反向证明**

        必须同时满足：

        \[
        \mathrm{present}=\mathrm{False},
        \quad
        \mathrm{domain}(e)=\mathrm{domain}(p),
        \quad
        \mathrm{completeness}=\mathrm{COMPLETE},
        \quad
        \mathrm{negative\_proof}=\mathrm{CLOSED\_WORLD}.
        \]

        **证据筛选顺序**

        1. 来源必须是 `OBSERVED_STATE`：配置中存在静态路由不等于 Loc-RIB
           中实际存在该路由；
        2. `Coverage.domain` 必须与 Claim 的精确路由域一致；
        3. `fact.prefix` 必须与目标前缀完全一致；
        4. `assess_applicability` 必须为 `APPLICABLE`，即 Case、主体、目标
           时间、Epoch、解析器/语义版本均适用。

        **当前实现边界**

        - 只支持单前缀查询，不支持分页或多前缀查询；查询语义按前缀性质确定：
          宿主前缀（IPv4 `/32`、IPv6 `/128`）按 `COVERING_PREFIXES` 读、
          真实网络前缀按 `EXACT_PREFIX` 读。逐 Peer 视图读取该邻居的集合后，
          根据请求选择匹配的前缀；
        - 四种视图（`loc_rib` / `adj_rib_out` / `adj_rib_in_pre_policy` /
          `adj_rib_in_post_policy`）Pilot-B 起均可由 `READ_BGP_ROUTE` 观察；
          逐 Peer 视图的 Peer 选择子进入查询参数（`args.peer`）与覆盖域。
          若某视图当前没有能力或设备不支持（如 soft-reconfiguration 未开启），
          `_route_queries` 产出无候选 + 明确缺口，**决不**用 Loc-RIB 的证明计划
          顶替——那样读回来的证据 domain 必然不匹配，白读一次还误导；
        - 入向前集合成员使用 `any`；其他视图沿用 `selected`；
        - 不判定正反证据之间的冲突，联合一致性留给 Checker。

        Args:
            subject: 已校验的 BGP 路由对象身份。
            args: 已校验的 `EXISTS` 参数。
            evaluation: 本次验证上下文 $\chi$。
            case_id: 当前 Case 标识。
            evidence: 可复用的证据记录集合。
            parser_version: 可选目标解析器版本约束。
            capabilities: 当前已注册只读能力。

        Returns:
            路由存在性检查的需求计划。
        """
        witness = EvidenceNeed(
            need_id="bgp_route.witness",
            role=RequirementRole.MANDATORY,
            evidence_kind="BGP_ROUTE_WITNESS",
            reason=f"Observe an exact route match with selection={args.selection}.",
        )
        absence = EvidenceNeed(
            need_id="bgp_route.absence",
            role=RequirementRole.MANDATORY,
            evidence_kind="BGP_ROUTE_ABSENCE",
            reason=f"Confirm no matching path with selection={args.selection} in the complete "
            "closed-world domain.",
        )
        # 视图闸（Pilot-B 起按视图收窄为"按能力申报"）：`RouteView` 的四种视图现在
        # 都由 `READ_BGP_ROUTE` 观察（`loc_rib` 读本机最优路由；逐 Peer 视图读该邻居
        # 方向的完整集合做成员判定）。不再一刀切拒绝非 `loc_rib`，而是把视图传入
        # 查询候选，由 `BgpRouteCapability.validate_request` 逐视图确认能力——若某个
        # 视图当前没有能力（或设备不支持，如 soft-reconfiguration 未开启），
        # `_route_queries` 自然产出无候选 + 明确缺口，而不是退化成一次 Loc-RIB 读取。
        #
        selection = bgp_route_selection(subject.table)
        if args.selection != selection:
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                missing_needs=[witness, absence],
                unresolved_reason=(
                    f"No route evidence contract covers selection={args.selection} "
                    f"in {subject.table}; this view supports selection={selection}."
                ),
            )

        route_capabilities = [
            capability
            for operation in sorted(capabilities.operations)
            if isinstance(capability := capabilities.get(operation), BgpRouteCapability)
        ]
        # 白名单只由**已知的** parser 版本构成：
        # - 调用方显式给了 `parser_version`：就用它；
        # - 否则取已注册路由能力声明的版本。
        # 两者都拿不到时是**空集**，语义是“没有任何版本可用”，必须 fail closed。
        # 这里绝不能用 `parsers or None`：空集是 falsy，一转手就变成“不施加约束”，
        # 于是“没有解析器”会被当成“任何解析器都行”，把不该复用的证据放进判定。
        parsers = (
            {parser_version}
            if parser_version is not None
            else {capability.parser_version for capability in route_capabilities}
        )

        satisfied: dict[str, list[str]] = {}
        for record in evidence:
            support = route_support(
                record, subject, args, evaluation, case_id=case_id, parser_versions=parsers
            )
            if support is not None:
                need = witness if support else absence
                satisfied.setdefault(need.need_id, []).append(record.evidence_id)

        # 已有一个证明方向可用就先返回，不因另一方向缺失而阻塞 Finding 生成。
        # 另一方向仍保留在 positive/negative_proof_needs 中，供 Checker 判断。
        if satisfied:
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                satisfied_needs={need_id: sorted(set(ids)) for need_id, ids in satisfied.items()},
            )

        if not evaluation.config_epoch or not evaluation.state_epoch:
            # 缺少目标 Epoch 时无法判断证据适用性；这是前置上下文绑定，
            # 不是对象发现，但同样属于“先补齐上下文再决定后续查询”的
            # UNRESOLVED_BINDING 情形。
            binding = EvidenceNeed(
                need_id="evaluation.epochs",
                role=RequirementRole.UNRESOLVED_BINDING,
                evidence_kind="EVALUATION_EPOCHS",
                reason="Bind the target config and state epochs before reusing route evidence.",
            )
            witness = witness.model_copy(update={"depends_on": [binding.need_id]})
            absence = absence.model_copy(update={"depends_on": [binding.need_id]})
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                missing_needs=[binding],
                unresolved_reason=binding.reason,
            )

        query_options, reason = self._route_queries(
            subject, evaluation, case_id, parsers, route_capabilities, witness, absence
        )
        return EvidenceRequirementPlan(
            positive_proof_needs=[witness],
            negative_proof_needs=[absence],
            missing_needs=[witness, absence],
            query_options=query_options,
            unresolved_reason=reason,
        )

    @staticmethod
    def _route_queries(
        subject: BgpRouteIdentity,
        evaluation: EvaluationContext,
        case_id: str,
        parsers: set[str],
        capabilities: Sequence[BgpRouteCapability],
        witness: EvidenceNeed,
        absence: EvidenceNeed,
    ) -> tuple[list[EvidenceQueryOption], str | None]:
        """Offer each compatible prefix-semantics read as a separate path."""
        if evaluation.target_time is not None or evaluation.target_time_end is not None:
            return [], "The live route capability cannot read a fixed target timestamp or window."
        if not parsers:
            # 空白名单是“没有任何版本可用”，不是“不设限制”。此时既不能复用已有
            # 证据，也不应据此规划新读取：任何一次读取产出的记录都会带着一个
            # 不在白名单里的 parser 版本，读回来同样不可用。
            return [], (
                "NO_SUPPORTED_PARSER: no registered capability supplies a parser version "
                "for this claim, so no evidence may be reused and no read may be planned."
            )
        if not capabilities:
            return [], "No supported capability can read the exact selected route."

        # 查询语义按目标前缀做确定性推导（与 Checker `route_support_detail` 共用
        # `default_route_query_semantics`，保证"规划读取的查询语义"与"证据判定
        # 的证明域"一致）：宿主前缀（/32、/128）是"目标主机是否被覆盖/可达"断言，
        # 必须按 COVERING_PREFIXES 读（否则 /32 精确查询会把"精确 /32 不在集合"
        # 错读成"没人通告该地址"）；真实网络前缀按 EXACT_PREFIX 读。该规则对
        # `loc_rib` 与逐 Peer 视图一视同仁：逐 Peer 视图是整读集合 + 本地按语义
        # 过滤（frr `_PER_PEER_SEMANTICS` v4 支持 EXACT/COVERING/MORE_SPECIFIC），
        # 覆盖语义尤其用于"邻居确实通告了某条覆盖目标主机的路由"的取证。
        semantics = default_route_query_semantics(subject.prefix)
        scope = ReadScope(vrf=subject.vrf, afi_safi=subject.afi_safi, table=subject.table)
        args: dict[str, object] = {"prefix": str(subject.prefix), "semantics": semantics.value}
        if subject.peer is not None:
            # 逐 Peer 视图：Peer 选择子进入查询参数，能力层据此构造带 Peer 的作用域；
            # 证据覆盖域因此含 Peer 段，永远不会与"另一个邻居/本机 Loc-RIB"串味。
            args["peer"] = str(subject.peer)
        options: list[EvidenceQueryOption] = []
        proof_statuses: set[NegativeProofStatus] = set()
        for capability in capabilities:
            if (
                capability.parser_version not in parsers
                or capability.semantic_model_version != evaluation.evidence_model_version
            ):
                continue
            try:
                capability.validate_request(
                    ReadRequest(
                        request_id="requirement-preview",
                        case_id=case_id,
                        operation=capability.operation,
                        device=subject.device,
                        scope=scope,
                        args=args,
                    )
                )
            except (ContractViolation, UnsupportedCapability):
                continue
            proof_statuses.add(capability.negative_proof)
            need_ids = [witness.need_id]
            if capability.negative_proof is NegativeProofStatus.CLOSED_WORLD:
                need_ids.append(absence.need_id)
            options.append(
                EvidenceQueryOption(
                    operation=capability.operation,
                    device=subject.device,
                    scope=scope,
                    args=args,
                    need_ids=need_ids,
                )
            )
        if not options:
            return [], "No route capability accepts the target scope, parser and semantic model."
        if NegativeProofStatus.CLOSED_WORLD not in proof_statuses:
            statuses = ", ".join(sorted(status.value for status in proof_statuses))
            return (
                options,
                f"The available reads cannot establish absence: negative_proof={statuses}.",
            )
        return options, None


class IpRouteRequirementRule:
    r"""`EXISTS(IP_ROUTE)` 的 IP RIB/FIB 证据需求规则。

    与 `BgpRouteRequirementRule` 同构，但作用于 `IpRouteIdentity`：回答"某条前缀
    是否已进入 zebra IP RIB / Linux FIB"。IP RIB/FIB 是**本机最优结果**，没有
    逐 Peer 视图，因此这里没有 `peer`、没有 RouteView 拆分。

    **语义推导与 `BgpRoute` 相同**

    `default_route_query_semantics`：真实网络前缀 → `EXACT_PREFIX`（支持）；
    宿主前缀 `/32`、`/128` → `COVERING_PREFIXES`（`IpRouteCapability` 当前不支持，
    这类 Claim 得到"可表达但不可验证"的明确缺口，而不是退回一次精确查询）。

    **查询候选**

    只规划 `READ_IP_ROUTE`（`ip_rib` / `fib` + `{prefix, semantics}`）。
    若 `ip_rib` 的 `EXACT_PREFIX` 空结果配 `COMPLETE + CLOSED_WORLD`，
    就能证明"该前缀不在 zebra IP RIB"，从而把证伪点从 BGP 层推进到转发平面。
    """

    rule_id: ClassVar[str] = "ip-route.exists.v1"

    def supports(self, claim: AtomicClaim, subject: ObjectIdentity, args: PredicateArgs) -> bool:
        r"""仅匹配 `EXISTS` + `IpRouteIdentity` + `ExistsArgs`。"""
        return (
            claim.predicate is PredicateName.EXISTS
            and isinstance(subject, IpRouteIdentity)
            and isinstance(args, ExistsArgs)
        )

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        r"""把已校验的 IP 路由存在性 Claim 交给路由需求解析。"""
        return self._resolve_route(
            cast(IpRouteIdentity, request.subject),
            cast(ExistsArgs, request.args),
            request.evaluation,
            request.case_id,
            request.evidence,
            request.parser_version,
            request.capabilities,
        )

    def _resolve_route(
        self,
        subject: IpRouteIdentity,
        args: ExistsArgs,
        evaluation: EvaluationContext,
        case_id: str,
        evidence: Iterable[EvidenceRecord],
        parser_version: str | None,
        capabilities: CapabilityRegistry,
    ) -> EvidenceRequirementPlan:
        r"""解析 `EXISTS(IP_ROUTE, selection=...)` 的正反证明条件。"""
        witness = EvidenceNeed(
            need_id="ip_route.witness",
            role=RequirementRole.MANDATORY,
            evidence_kind="IP_ROUTE_WITNESS",
            reason=f"Observe an exact route match with selection={args.selection} in "
            f"the {subject.device}/{subject.vrf} {subject.table} table.",
        )
        absence = EvidenceNeed(
            need_id="ip_route.absence",
            role=RequirementRole.MANDATORY,
            evidence_kind="IP_ROUTE_ABSENCE",
            reason=f"Confirm no matching path with selection={args.selection} in the complete "
            "closed-world domain.",
        )
        if args.selection != "selected":
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                missing_needs=[witness, absence],
                unresolved_reason=(
                    f"No IP route evidence contract covers selection={args.selection}."
                ),
            )

        route_capabilities = [
            capability
            for operation in sorted(capabilities.operations)
            if isinstance(capability := capabilities.get(operation), IpRouteCapability)
            and capability.selection == args.selection
        ]
        parsers = (
            {parser_version}
            if parser_version is not None
            else {capability.parser_version for capability in route_capabilities}
        )

        satisfied: dict[str, list[str]] = {}
        for record in evidence:
            support = ip_route_support(
                record, subject, args, evaluation, case_id=case_id, parser_versions=parsers
            )
            if support is not None:
                need = witness if support else absence
                satisfied.setdefault(need.need_id, []).append(record.evidence_id)

        if satisfied:
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                satisfied_needs={need_id: sorted(set(ids)) for need_id, ids in satisfied.items()},
            )

        if not evaluation.config_epoch or not evaluation.state_epoch:
            binding = EvidenceNeed(
                need_id="evaluation.epochs",
                role=RequirementRole.UNRESOLVED_BINDING,
                evidence_kind="EVALUATION_EPOCHS",
                reason="Bind the target config and state epochs before reusing IP route evidence.",
            )
            witness = witness.model_copy(update={"depends_on": [binding.need_id]})
            absence = absence.model_copy(update={"depends_on": [binding.need_id]})
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                missing_needs=[binding],
                unresolved_reason=binding.reason,
            )

        query_options, reason = self._route_queries(
            subject, evaluation, case_id, parsers, route_capabilities, witness, absence
        )
        return EvidenceRequirementPlan(
            positive_proof_needs=[witness],
            negative_proof_needs=[absence],
            missing_needs=[witness, absence],
            query_options=query_options,
            unresolved_reason=reason,
        )

    @staticmethod
    def _route_queries(
        subject: IpRouteIdentity,
        evaluation: EvaluationContext,
        case_id: str,
        parsers: set[str],
        capabilities: Sequence[IpRouteCapability],
        witness: EvidenceNeed,
        absence: EvidenceNeed,
    ) -> tuple[list[EvidenceQueryOption], str | None]:
        """Offer each compatible prefix-semantics IP route read as a separate path."""
        if evaluation.target_time is not None or evaluation.target_time_end is not None:
            return [], (
                "The live IP route capability cannot read a fixed target timestamp or window."
            )
        if not parsers:
            return [], (
                "NO_SUPPORTED_PARSER: no registered capability supplies a parser version "
                "for this claim, so no evidence may be reused and no read may be planned."
            )
        if not capabilities:
            return [], "No supported capability can read the exact selected IP route."

        semantics = default_route_query_semantics(subject.prefix)
        scope = ReadScope(vrf=subject.vrf, afi_safi=subject.afi_safi, table=subject.table)
        args = {"prefix": str(subject.prefix), "semantics": semantics.value}
        options: list[EvidenceQueryOption] = []
        proof_statuses: set[NegativeProofStatus] = set()
        for capability in capabilities:
            if (
                capability.parser_version not in parsers
                or capability.semantic_model_version != evaluation.evidence_model_version
            ):
                continue
            try:
                capability.validate_request(
                    ReadRequest(
                        request_id="requirement-preview",
                        case_id=case_id,
                        operation=capability.operation,
                        device=subject.device,
                        scope=scope,
                        args=args,
                    )
                )
            except (ContractViolation, UnsupportedCapability):
                continue
            proof_statuses.add(capability.negative_proof)
            need_ids = [witness.need_id]
            if capability.negative_proof is NegativeProofStatus.CLOSED_WORLD:
                need_ids.append(absence.need_id)
            options.append(
                EvidenceQueryOption(
                    operation=capability.operation,
                    device=subject.device,
                    scope=scope,
                    args=args,
                    need_ids=need_ids,
                )
            )
        if not options:
            return [], "No IP route capability accepts the target scope, parser and semantic model."
        if NegativeProofStatus.CLOSED_WORLD not in proof_statuses:
            statuses = ", ".join(sorted(status.value for status in proof_statuses))
            return (
                options,
                f"The available reads cannot establish absence: negative_proof={statuses}.",
            )
        return options, None


class BgpPeerRequirementRule:
    r"""`EQUALS(BGP_PEER, attribute)` 的证据需求规则。

    **一个需求服务两个方向**

    与 `EXISTS` 不同，`EQUALS` 的正反证明来自**同一类观测**：

    - 观测到 `session_state = Established` → 支持 `EQUALS(..., Established)` 为真；
    - 观测到 `session_state = Active` → 直接支持它为假。

    后者不需要“枚举所有邻居”或“证明这个 Peer 不存在”，因此
    `positive_proof_needs` 与 `negative_proof_needs` 是同一条需求，只配一次读取。
    把它拆成“见证需求 + 缺失证明需求”会诱导调用方去补一次没有意义的全表读取。

    **只规划精确读取**

    候选查询固定为 `READ_BGP_PEER` + `{"peer": ...}`。邻居枚举
    （`READ_BGP_PEER_STATUS`）不在候选里：它的证据域是四段清单域，读回来也
    落不进本 Claim 的五段会话域，白读一次还会给出误导性缺口。

    **本轮只支持 `session_state`**

    属性契约由 `PEER_EQUALS_ATTRIBUTES` 给出。事实模型能保存 `remote_as` 等字段，
    但整数/自由文本属性域尚未定义；遇到这类 Claim 时返回 `unimplemented=True`
    并说明缺的是**属性契约**，不生成查询候选。
    """

    rule_id: ClassVar[str] = "bgp-peer.equals.v1"

    def supports(self, claim: AtomicClaim, subject: ObjectIdentity, args: PredicateArgs) -> bool:
        """Resolve exact peer attributes for equality or membership."""
        return (
            isinstance(subject, BgpPeerIdentity)
            and (
                (claim.predicate is PredicateName.EQUALS and isinstance(args, EqualsArgs))
                or (claim.predicate is PredicateName.IN_SET and isinstance(args, InSetArgs))
            )
        )

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        r"""解析精确 Peer 属性比较的正反条件与当前缺口。"""
        return self._resolve_peer(
            cast(BgpPeerIdentity, request.subject),
            cast(EqualsArgs | InSetArgs, request.args),
            request.evaluation,
            request.case_id,
            request.evidence,
            request.parser_version,
            request.capabilities,
        )

    def _resolve_peer(
        self,
        subject: BgpPeerIdentity,
        args: EqualsArgs | InSetArgs,
        evaluation: EvaluationContext,
        case_id: str,
        evidence: Iterable[EvidenceRecord],
        parser_version: str | None,
        capabilities: CapabilityRegistry,
    ) -> EvidenceRequirementPlan:
        r"""生成“读一次该 Peer 的该属性”的需求计划。

        Args:
            subject: 已校验的 BGP Peer 身份（含精确地址与五段域）。
            args: 已归一化的 `EQUALS` 参数；`expected` 是规范取值。
            evaluation: 本次验证上下文 $\chi$。
            case_id: 当前 Case 标识。
            evidence: 可复用的证据记录集合。
            parser_version: 可选的目标解析器版本约束。
            capabilities: 当前已注册只读能力。

        Returns:
            单条观测需求的计划；缺契约或缺能力时显式标记，不虚构查询。
        """
        need = EvidenceNeed(
            need_id=f"bgp_peer.{args.attribute}",
            role=RequirementRole.MANDATORY,
            evidence_kind="BGP_PEER_SESSION_STATE",
            reason=(
                f"Observe {args.attribute} of BGP peer {subject.peer} in "
                f"{subject.device}/{subject.vrf}/{subject.afi_safi}."
            ),
        )
        if args.attribute not in PEER_EQUALS_ATTRIBUTES:
            return EvidenceRequirementPlan(
                positive_proof_needs=[need],
                negative_proof_needs=[need],
                missing_needs=[need],
                unresolved_reason=(
                    f"NO_PEER_ATTRIBUTE_CONTRACT: {args.attribute} is stored in the peer fact "
                    "but has no attribute domain for EQUALS yet"
                ),
                unimplemented=True,
            )

        peer_capabilities = [
            capability
            for operation in sorted(capabilities.operations)
            if isinstance(capability := capabilities.get(operation), BgpPeerReadCapability)
        ]
        # 与路由规则同一口径：白名单只由**已知的** parser 版本构成。
        # 拿不到就是空集（排除全部），绝不用 `parsers or None` 把“没有解析器”
        # 降级成“任何解析器都行”。
        parsers = (
            {parser_version}
            if parser_version is not None
            else {capability.parser_version for capability in peer_capabilities}
        )

        satisfied: list[str] = []
        for record in evidence:
            reading = read_peer_attribute(
                record,
                subject,
                args.attribute,
                evaluation,
                case_id=case_id,
                parser_versions=parsers,
            )
            if reading.support is PeerAttributeSupport.OBSERVED:
                satisfied.append(record.evidence_id)

        if satisfied:
            return EvidenceRequirementPlan(
                positive_proof_needs=[need],
                negative_proof_needs=[need],
                satisfied_needs={need.need_id: sorted(set(satisfied))},
            )

        if not evaluation.config_epoch or not evaluation.state_epoch:
            # 没有目标 Epoch 就无法判断证据适用性；这是上下文绑定，不是对象发现。
            binding = EvidenceNeed(
                need_id="evaluation.epochs",
                role=RequirementRole.UNRESOLVED_BINDING,
                evidence_kind="EVALUATION_EPOCHS",
                reason="Bind the target config and state epochs before reading peer state.",
            )
            need = need.model_copy(update={"depends_on": [binding.need_id]})
            return EvidenceRequirementPlan(
                positive_proof_needs=[need],
                negative_proof_needs=[need],
                missing_needs=[binding],
                unresolved_reason=binding.reason,
            )

        query_options, reason = self._peer_queries(
            subject, evaluation, case_id, parsers, peer_capabilities, need
        )
        return EvidenceRequirementPlan(
            positive_proof_needs=[need],
            negative_proof_needs=[need],
            missing_needs=[need],
            query_options=query_options,
            unresolved_reason=reason,
        )

    @staticmethod
    def _peer_queries(
        subject: BgpPeerIdentity,
        evaluation: EvaluationContext,
        case_id: str,
        parsers: set[str],
        capabilities: Sequence[BgpPeerReadCapability],
        need: EvidenceNeed,
    ) -> tuple[list[EvidenceQueryOption], str | None]:
        """Offer each compatible exact-peer read as a path for the single need."""
        if evaluation.target_time is not None or evaluation.target_time_end is not None:
            return [], "The live peer capability cannot read a fixed target timestamp or window."
        if not capabilities:
            # 先判“有没有能力”，再判“有没有 parser”：只剩枚举能力时，
            # 真正的原因是“枚举无法回答单 Peer 问题”，而不是解析器白名单为空。
            return [], (
                "No supported capability can read one exact BGP peer session; "
                "listing neighbours cannot answer a single-peer state claim."
            )
        if not parsers:
            return [], (
                "NO_SUPPORTED_PARSER: no registered capability supplies a parser version "
                "for this claim, so no evidence may be reused and no read may be planned."
            )

        # 会话视图没有表维度：作用域只带 VRF 与地址族，避免把不存在的维度写进域。
        scope = ReadScope(vrf=subject.vrf, afi_safi=subject.afi_safi)
        args = {"peer": str(subject.peer)}
        options: list[EvidenceQueryOption] = []
        for capability in capabilities:
            if (
                capability.parser_version not in parsers
                or capability.semantic_model_version != evaluation.evidence_model_version
            ):
                continue
            try:
                capability.validate_request(
                    ReadRequest(
                        request_id="requirement-preview",
                        case_id=case_id,
                        operation=capability.operation,
                        device=subject.device,
                        scope=scope,
                        args=args,
                    )
                )
            except (ContractViolation, UnsupportedCapability):
                continue
            options.append(
                EvidenceQueryOption(
                    operation=capability.operation,
                    device=subject.device,
                    scope=scope,
                    args=args,
                    need_ids=[need.need_id],
                )
            )
        if not options:
            return [], (
                "No peer capability accepts the exact peer, parser and semantic model "
                f"{evaluation.evidence_model_version}."
            )
        return options, None


class PolicyConfigRequirementRule:
    """Require one current or historical config observation with a local policy closure."""

    rule_id: ClassVar[str] = "routing-policy.evaluate.v1"

    def supports(self, claim: AtomicClaim, subject: ObjectIdentity, args: PredicateArgs) -> bool:
        return (
            claim.predicate is PredicateName.POLICY_EVALUATES_TO
            and isinstance(subject, RoutingPolicyIdentity)
            and isinstance(args, PolicyEvaluatesToArgs)
        )

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        subject = cast(RoutingPolicyIdentity, request.subject)
        args = cast(PolicyEvaluatesToArgs, request.args)
        need = EvidenceNeed(
            need_id="routing_policy.complete_snapshot",
            role=RequirementRole.MANDATORY,
            evidence_kind="POLICY_CONFIG_SNAPSHOT",
            reason=(
                "Complete policy closure (route-map sequences + referenced "
                "prefix-lists) from one approved config observation."
            ),
        )
        inventory = EvidenceNeed(
            need_id="routing_policy.sequence_inventory", role=RequirementRole.MANDATORY,
            evidence_kind="ROUTE_MAP_SEQUENCE_INVENTORY",
            reason="Identify every route-map sequence before inspecting referenced lists.",
        )
        need = need.model_copy(update={"depends_on": [inventory.need_id]})
        list_condition = EvidenceNeed(
            need_id="routing_policy.referenced_lists", role=RequirementRole.CONDITIONAL,
            evidence_kind="POLICY_PREFIX_LISTS", activation="UNKNOWN",
            reason="Whether prefix-lists are required depends on the complete sequence inventory.",
            depends_on=[inventory.need_id],
        )
        records = request.evidence
        capability = (
            request.capabilities.get(READ_DEVICE_CONFIG)
            if READ_DEVICE_CONFIG in request.capabilities.operations else None
        )
        parser_version = request.parser_version or (
            capability.parser_version if capability is not None else None
        )
        options = []
        if (
            isinstance(capability, DeviceConfigCapability)
            and capability.parser_version == parser_version
            and capability.semantic_model_version == CONFIG_SEMANTIC_MODEL_VERSION
            and request.evaluation.target_time is None
            and request.evaluation.target_time_end is None
        ):
            options.append(EvidenceQueryOption(
                operation=READ_DEVICE_CONFIG,
                device=subject.device,
                scope=ReadScope(vrf=subject.vrf, afi_safi=subject.afi_safi),
                args={"section": "bgp"},
                claim_target=InvestigationTarget(
                    device=subject.device, vrf=subject.vrf, afi_safi=subject.afi_safi,
                    stage=subject.stage, policy_name=subject.policy_name, prefix=args.input_prefix,
                ),
                need_ids=[inventory.need_id],
            ))

        def applies(record: EvidenceRecord, subject_key: str) -> bool:
            return (
                (parser_version is None or record.parser_version == parser_version)
                and policy_config_fragment_applies(
                    record, case_id=request.case_id, subject_key=subject_key,
                    evaluation=request.evaluation,
                )
            )

        seq = [
            record for record in records
            if applies(record, subject.domain) and record.fact.get("kind") == "route_map_sequence"
        ]
        if not seq or any(record.fact.get("normalization_complete") is not True for record in seq):
            return EvidenceRequirementPlan(
                positive_proof_needs=[inventory, list_condition, need],
                negative_proof_needs=[inventory, list_condition, need],
                satisfied_needs={},
                missing_needs=[inventory, list_condition],
                query_options=options,
                unresolved_reason="MISSING_POLICY_SNAPSHOT: no eligible complete policy closure.",
            )

        # 2) 同一次观测 + 同一摘要才是同一份快照；跨快照满足 → 歧义。
        groups: dict[tuple[str, str], list[EvidenceRecord]] = {}
        for record in seq:
            digest = record.source_config_digest
            if digest:
                groups.setdefault((record.observation_id, digest), []).append(record)
        if len(groups) != 1:
            return EvidenceRequirementPlan(
                positive_proof_needs=[inventory, list_condition, need],
                negative_proof_needs=[inventory, list_condition, need],
                satisfied_needs={},
                missing_needs=[inventory, list_condition],
                unresolved_reason=(
                    "AMBIGUOUS_POLICY_SNAPSHOT: the policy closure fragments span multiple "
                    "distinct snapshots."
                ),
            )
        (seq_group,) = groups.values()
        if not policy_sequences_complete(seq_group):
            return EvidenceRequirementPlan(
                positive_proof_needs=[inventory, list_condition, need],
                negative_proof_needs=[inventory, list_condition, need],
                missing_needs=[inventory, list_condition],
                query_options=options,
                unresolved_reason=(
                    "INCOMPLETE_POLICY_SNAPSHOT: route-map sequence inventory is incomplete."
                ),
            )
        used = {record.evidence_id for record in seq_group}

        # 3) 引用的 prefix-list 必须与序列同（观测, 摘要）到场，否则闭包不完整。
        referenced = {
            match["name"]
            for record in seq_group
            for match in [record.fact.get("match") or {}]
            if isinstance(match, dict) and match.get("kind") == "PREFIX_LIST_REF"
            and isinstance(match.get("name"), str)
        }
        missing_lists: list[str] = []
        list_refs: set[str] = set()
        for name in sorted(referenced):
            pl_key = json.dumps(["PREFIX_LIST", subject.device, name], separators=(",", ":"))
            pl = [
                record
                for record in records
                if (
                    applies(record, pl_key)
                    and record.fact.get("kind") == "prefix_list"
                    and record.fact.get("name") == name
                    and record.fact.get("normalization_complete") is True
                    and config_facts_can_be_combined(seq_group[0], record)
                )
            ]
            if not pl:
                missing_lists.append(f"prefix-list:{name}")
                continue
            list_refs.update(record.evidence_id for record in pl)

        list_condition = list_condition.model_copy(update={
            "activation": "TRUE" if referenced else "FALSE",
        })
        constituents = [inventory, list_condition, need]
        satisfied = {inventory.need_id: sorted(record.evidence_id for record in seq_group)}
        if missing_lists:
            return EvidenceRequirementPlan(
                positive_proof_needs=constituents,
                negative_proof_needs=constituents,
                satisfied_needs=satisfied,
                missing_needs=[list_condition],
                query_options=[
                    option.model_copy(update={"need_ids": [list_condition.need_id]})
                    for option in options
                ],
                unresolved_reason=(
                    "MISSING_PREFIX_LIST: referenced prefix-list evidence is missing "
                    f"({', '.join(missing_lists)})."
                ),
            )
        if referenced:
            satisfied[list_condition.need_id] = sorted(list_refs)
            used.update(list_refs)
            need = need.model_copy(update={
                "depends_on": [inventory.need_id, list_condition.need_id],
            })
            constituents[-1] = need
        satisfied[need.need_id] = sorted(used)
        return EvidenceRequirementPlan(
            positive_proof_needs=constituents,
            negative_proof_needs=constituents,
            satisfied_needs=satisfied,
        )


class PolicyBindingRequirementRule:
    rule_id: ClassVar[str] = "bgp-peer.explicit-route-map-binding.v1"

    def supports(self, claim: AtomicClaim, subject: ObjectIdentity, args: PredicateArgs) -> bool:
        return (
            claim.predicate is PredicateName.RELATION_EXISTS
            and isinstance(subject, BgpPeerIdentity) and isinstance(args, RelationExistsArgs)
        )

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        subject = cast(BgpPeerIdentity, request.subject)
        args = cast(RelationExistsArgs, request.args)
        need = EvidenceNeed(
            need_id="bgp_peer.explicit_policy_binding", role=RequirementRole.MANDATORY,
            evidence_kind="EXPLICIT_PEER_POLICY_BINDING",
            reason="Observe a source-backed route-map binding for these exact endpoints.",
        )
        parsers = frozenset({request.parser_version or CONFIG_PARSER_VERSION})
        refs = sorted({
            record.evidence_id for record in request.evidence
            if binding_support(
                record, subject, args, request.evaluation, case_id=request.case_id,
                parser_versions=parsers,
            )[0] is True
        })
        if refs:
            return EvidenceRequirementPlan(
                positive_proof_needs=[need], satisfied_needs={need.need_id: refs},
            )

        policy = args.policy.identity
        target = InvestigationTarget(
            device=subject.device, vrf=subject.vrf, afi_safi=subject.afi_safi,
            peer=str(subject.peer), stage=policy["stage"], policy_name=policy["policy_name"],
        )
        capability = (
            request.capabilities.get(READ_DEVICE_CONFIG)
            if READ_DEVICE_CONFIG in request.capabilities.operations else None
        )
        options = []
        if (
            isinstance(capability, DeviceConfigCapability)
            and capability.parser_version == CONFIG_PARSER_VERSION
            and capability.parser_version in parsers
            and capability.semantic_model_version == request.evaluation.evidence_model_version
            and request.evaluation.target_time is None
            and request.evaluation.target_time_end is None
        ):
            options.append(EvidenceQueryOption(
                operation=READ_DEVICE_CONFIG, device=subject.device,
                scope=ReadScope(vrf=subject.vrf, afi_safi=subject.afi_safi),
                args={"section": "bgp"}, claim_target=target, need_ids=[need.need_id],
            ))
        return EvidenceRequirementPlan(
            positive_proof_needs=[need], missing_needs=[need], query_options=options,
            unresolved_reason=(
                "Missing explicit binding witness. The config view cannot prove binding absence."
            ),
        )


class VrrpPriorityRequirementRule:
    rule_id: ClassVar[str] = "vrrp-instance.effective-priority.v1"

    def supports(self, claim: AtomicClaim, subject: ObjectIdentity, args: PredicateArgs) -> bool:
        return (
            claim.predicate is PredicateName.COMPARE
            and isinstance(subject, VrrpInstanceIdentity) and isinstance(args, CompareArgs)
        )

    def resolve(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        subject = cast(VrrpInstanceIdentity, request.subject)
        need = EvidenceNeed(
            need_id="vrrp_instance.effective_priority", role=RequirementRole.MANDATORY,
            evidence_kind="OBSERVED_VRRP_EFFECTIVE_PRIORITY",
            reason="Observe the effective priority of this exact VRRP instance.",
        )
        parsers = frozenset({request.parser_version or VRRP_PARSER_VERSION})
        refs = sorted({
            record.evidence_id for record in request.evidence
            if vrrp_priority(
                record, subject, request.evaluation, case_id=request.case_id,
                parser_versions=parsers,
            )[0] is not None
        })
        if refs:
            return EvidenceRequirementPlan(
                positive_proof_needs=[need], negative_proof_needs=[need],
                satisfied_needs={need.need_id: refs},
            )

        capability = (
            request.capabilities.get(READ_VRRP_STATUS)
            if READ_VRRP_STATUS in request.capabilities.operations else None
        )
        options = []
        evaluation = request.evaluation
        if (
            isinstance(capability, VrrpStatusCapability)
            and capability.parser_version == VRRP_PARSER_VERSION
            and capability.parser_version in parsers
            and capability.semantic_model_version == evaluation.evidence_model_version
            and evaluation.config_epoch and evaluation.state_epoch
            and evaluation.target_time is None and evaluation.target_time_end is None
        ):
            options.append(EvidenceQueryOption(
                operation=READ_VRRP_STATUS, device=subject.device, scope=ReadScope(),
                claim_target=InvestigationTarget(
                    device=subject.device, interface=subject.interface, vrid=subject.vrid,
                    family=subject.family,
                ),
                need_ids=[need.need_id],
            ))
        return EvidenceRequirementPlan(
            positive_proof_needs=[need], negative_proof_needs=[need],
            missing_needs=[need], query_options=options,
            unresolved_reason="No applicable observed priority for this instance and epochs.",
        )


def build_default_requirement_rules() -> RequirementRuleRegistry:
    r"""构造首个版本的默认 $\Gamma$ 规则表。

    Returns:
        预置 BGP 路由、BGP 单 Peer 属性与整策略快照规则的注册表。
    """
    return RequirementRuleRegistry(
        [
            BgpRouteRequirementRule(), IpRouteRequirementRule(), BgpPeerRequirementRule(),
            PolicyConfigRequirementRule(), PolicyBindingRequirementRule(),
            VrrpPriorityRequirementRule(),
        ]
    )


class EvidenceRequirementResolver:
    r"""基于已有证据与已注册能力解析证据需求计划（$\Gamma$）。

    **形式化职责**

    \[
    \operatorname{resolve}(p,\chi,\mathcal E;\mathcal C_t)
    \rightarrow\pi,
    \]

    其中 $p$ 是 Atomic Claim，$\chi$ 是评估上下文，$\mathcal E$ 是当前
    可复用证据，$\mathcal C_t$ 是已注册只读能力，$\pi$ 是
    `EvidenceRequirementPlan`。

    **解析步骤**

    1. 通过 `ObjectSchemaRegistry` 校验对象身份与 Claim Scope；
    2. 通过 `PredicateRegistry` 校验谓词适用性与参数 Schema；
    3. 把已校验输入交给 `RequirementRuleRegistry`，由首个匹配的需求规则
       解析该类对象/谓词组合；
    4. 规则筛选已有证据的时间、版本、来源、覆盖与主体适用性；
    5. 规则生成正反需求、已满足引用、缺口与查询候选。

    **当前实现边界**

    - 默认规则表包含 `EXISTS(BGP_ROUTE)`、`EQUALS(BGP_PEER)` 与整策略快照；
    - 路由规则只支持 `selection="selected"`，且只观察 Loc-RIB；
    - 对端属性规则只裁决 `PEER_EQUALS_ATTRIBUTES` 内的属性（当前
      `session_state`），候选查询只有 `READ_BGP_PEER`；
    - 本类不执行 I/O，不判断授权/预算，不生成 Finding。
    """

    def __init__(
        self,
        capabilities: CapabilityRegistry,
        *,
        objects: ObjectSchemaRegistry | None = None,
        predicates: PredicateRegistry | None = None,
        rules: RequirementRuleRegistry | None = None,
    ) -> None:
        r"""构造证据需求解析器。

        Args:
            capabilities: 系统已注册的只读能力；用于判断是否存在可满足
                缺口的查询候选。
            objects: 可选的对象 Schema 注册表。若 Runtime/Checker 使用自定义
                对象类型，应传入同一实例，避免 $\Gamma$ 与 Checker 看到不同的
                身份 Schema。
            predicates: 可选的谓词注册表。省略时基于 `objects` 构造首个
                谓词注册表；传入共享实例可保证谓词校验与 Checker 分派一致。
            rules: 可选的需求规则表。省略时使用 `build_default_requirement_rules`；
                新增协议/谓词时注入包含自定义规则的表即可，无需修改本类。
        """
        self._capabilities = capabilities
        self._objects = objects if objects is not None else ObjectSchemaRegistry()
        self._predicates = (
            predicates if predicates is not None else build_first_registry(self._objects)
        )
        self._rules = rules if rules is not None else build_default_requirement_rules()

    @property
    def capabilities(self) -> CapabilityRegistry:
        """The read registry shared by requirement rules and Host preflight."""
        return self._capabilities

    @property
    def predicates(self) -> PredicateRegistry:
        """The predicate specifications used during claim admission."""
        return self._predicates

    def validate_claim(
        self, claim: AtomicClaim
    ) -> tuple[ObjectIdentity, PredicateSpec, PredicateArgs]:
        subject = self._objects.validate_claim(claim)
        spec, args = self._predicates.validate(claim)
        if (
            isinstance(subject, BgpRouteIdentity) and isinstance(args, ExistsArgs)
            and "selection" not in claim.args
        ):
            args = args.model_copy(update={"selection": bgp_route_selection(subject.table)})
        return subject, spec, cast(PredicateArgs, args)

    def preview(self, request: RequirementResolution) -> EvidenceRequirementPlan:
        """Assess a validated claim's available evidence and possible reads without I/O."""
        return self._rules.resolve(request)

    def resolve(
        self,
        claim: AtomicClaim,
        evaluation: EvaluationContext,
        *,
        case_id: str,
        evidence: Iterable[EvidenceRecord] = (),
        parser_version: str | None = None,
    ) -> EvidenceRequirementPlan:
        r"""为一条 Atomic Claim 解析正反证明条件与当前取证缺口。

        Args:
            claim: 待检查的原子命题 $p$。其对象身份、Scope、谓词与参数都会
                先经过对象/谓词注册表校验。
            evaluation: 本次验证的评估上下文 $\chi$，包含目标时间、目标
                Epoch 与 Checker/语义模型版本要求。
            case_id: 当前诊断 Case 标识；用于拒绝跨 Case 的证据复用。
            evidence: 当前可复用的证据记录集合；通常是 Ledger 按 Case 与主体
                筛选后的结果。省略时表示尚未持有任何证据。
            parser_version: 可选的目标解析器版本约束。省略时，若存在对应
                路由能力，则接受这些能力声明的解析器版本；若既无能力又未显式
                指定，则已有路由证据不会因解析器版本被过滤，调用方应显式
                传入目标版本以避免过度复用。

        Returns:
            证据需求计划 $\pi$。

        Raises:
            InvalidClaim: 谓词未注册、谓词不适用于对象类型，或参数不符合
                谓词 Schema。
            IncompleteObjectIdentity: 对象身份缺少必需键，应先执行对象发现。
            ContractViolation: 对象身份与 Claim Scope 冲突，或没有规则声明
                负责该对象/谓词组合。

        **语义**

        - 本方法只读，不执行 `query_options`；查询候选仍需后续授权与 Gateway。
        - 已有一个证明方向可用时，不强制补齐另一方向，避免 Over-Verification。
        - `positive_proof_needs` / `negative_proof_needs` 指基础谓词真值方向，
          不是 Claim 的断言极性；调用方必须结合 `claim.polarity` 解释。
        """
        subject, _, args = self.validate_claim(claim)
        return self.preview(
            RequirementResolution(
                claim=claim,
                subject=subject,
                args=args,
                evaluation=evaluation,
                case_id=case_id,
                evidence=tuple(evidence),
                parser_version=parser_version,
                capabilities=self._capabilities,
            )
        )
