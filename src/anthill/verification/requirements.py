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

首个版本只覆盖 `EXISTS(BGP_ROUTE)` 与 `EQUALS(BGP_PEER)` 两类需求；
分派逻辑仍是本模块内的硬编码规则，尚未抽象为可注册的 $\Gamma$ 插件表。
新增协议或谓词时，不能只增加 Parser 或 Capability，还需要补充对应的
证据需求语义。
"""

from collections.abc import Iterable
from enum import StrEnum
from typing import Any

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import EvidenceOrigin, NegativeProofStatus
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.contracts.network import ReadScope
from anthill.evidence.applicability import EvidenceApplicability, assess_applicability
from anthill.evidence.coverage import can_prove_absence
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.args import EqualsArgs, ExistsArgs
from anthill.verification.objects import BgpPeerIdentity, BgpRouteIdentity, ObjectSchemaRegistry
from anthill.verification.predicates import PredicateRegistry, build_first_registry

# 当前 Γ 已定义证明条件的 BGP 路由 `selection` 取值。
# 能力能读什么，不等于 Γ 能可靠判什么：即使某个适配器声明支持
# `selection="any"`，在 "any" 的证据语义与正反证明条件尚未定义前，
# 本解析器也不能复用按 "selected" 采集的证据。
_ROUTE_SELECTION_CONTRACTS = frozenset({"selected"})


class RequirementRole(StrEnum):
    r"""证据需求在计划中的角色。

    - `MANDATORY`：特定检查不可缺少的身份、模型或语义前提；
    - `ALTERNATIVE`：不同查询/证据方案可以满足同一种验证需要；
    - `CONDITIONAL`：仅特定证明方向或进一步分析才需要的材料；
    - `OPTIONAL`：对当前判断有帮助、但不属于当前方向最小充分条件的材料；
    - `UNRESOLVED_BINDING`：必须先补齐前置上下文或对象绑定，才能确定
      后续应该查询哪个对象。

    **当前实现范围**

    首个 $\Gamma$ 只产生 `MANDATORY` 与 `UNRESOLVED_BINDING`。
    `ALTERNATIVE`、`CONDITIONAL` 与 `OPTIONAL` 已保留语义位置，但当前
    解析器尚未生成它们；声明枚举值不代表对应的选择或裁剪逻辑已经实现。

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

    模型暂不校验 `depends_on` 是否真的引用同一计划中的其他需求，也不校验
    `need_id` 在计划内唯一；这些一致性由构造计划的责任方保证。
    """

    need_id: str = Field(min_length=1)
    role: RequirementRole
    evidence_kind: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)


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
    need_ids: list[str] = Field(min_length=1)


class EvidenceRequirementPlan(StrictModel):
    r"""一次 $\Gamma(p,\chi,\mathcal E)$ 解析得到的需求计划。

    形式化表示为：

    \[
    \pi=(\mathcal N^{+},\mathcal N^{-},\mathcal S,\mathcal M,\mathcal Q,r),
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
    - $r$ 是无法继续或某方向受阻的说明 `unresolved_reason`。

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

    **当前实现边界**

    - 不校验 `satisfied_needs` 的键、`query_options.need_ids` 与
      `depends_on` 是否全部引用本计划声明的需求；
    - `satisfied_needs` 只保存 `evidence_id`，完整 `EvidenceRef` 与内容
      由 Ledger 解析；
    - 不携带 Claim 身份或 $\chi$ 的副本；调用方应保留原
      `AtomicClaim` 与 `EvaluationContext`，以便正确解释极性、时间与版本。
    """

    positive_proof_needs: list[EvidenceNeed] = Field(default_factory=list)
    negative_proof_needs: list[EvidenceNeed] = Field(default_factory=list)
    satisfied_needs: dict[str, list[str]] = Field(default_factory=dict)
    missing_needs: list[EvidenceNeed] = Field(default_factory=list)
    query_options: list[EvidenceQueryOption] = Field(default_factory=list)
    unresolved_reason: str | None = None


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
    3. 按对象类型与参数类型分派到具体需求规则；
    4. 筛选已有证据的时间、版本、来源、覆盖与主体适用性；
    5. 生成正反需求、已满足引用、缺口与查询候选。

    **当前实现边界**

    - 只实现 `EXISTS(BGP_ROUTE)` 与 `EQUALS(BGP_PEER)` 两类规则；
    - 分派仍是 `isinstance` 硬编码，不是可注册的 $\Gamma$ 插件表；
      新增协议/谓词需要修改本类，这是相对设计文档扩展目标的已知偏差；
    - 路由规则只支持 `selection="selected"`；
    - 对端会话状态目前没有受支持的读能力，因此只声明需求，不提供查询；
    - 本类不执行 I/O，不判断授权/预算，不生成 Finding。
    """

    def __init__(
        self,
        capabilities: CapabilityRegistry,
        *,
        objects: ObjectSchemaRegistry | None = None,
        predicates: PredicateRegistry | None = None,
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
        """
        self._capabilities = capabilities
        self._objects = objects if objects is not None else ObjectSchemaRegistry()
        self._predicates = (
            predicates if predicates is not None else build_first_registry(self._objects)
        )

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
                路由能力，则采用该能力声明的解析器版本；若既无能力又未显式
                指定，则已有路由证据不会因解析器版本被过滤，调用方应显式
                传入目标版本以避免过度复用。

        Returns:
            证据需求计划 $\pi$。

        Raises:
            InvalidClaim: 谓词未注册、谓词不适用于对象类型，或参数不符合
                谓词 Schema。
            IncompleteObjectIdentity: 对象身份缺少必需键，应先执行对象发现。
            ContractViolation: 对象身份与 Claim Scope 冲突，或该谓词/对象
                组合尚无对应的 $\Gamma$ 规则。

        **语义**

        - 本方法只读，不执行 `query_options`；查询候选仍需后续授权与 Gateway。
        - 已有一个证明方向可用时，不强制补齐另一方向，避免 Over-Verification。
        - `positive_proof_needs` / `negative_proof_needs` 指基础谓词真值方向，
          不是 Claim 的断言极性；调用方必须结合 `claim.polarity` 解释。
        """
        subject = self._objects.validate_claim(claim)
        _, args = self._predicates.validate(claim)
        if isinstance(subject, BgpRouteIdentity) and isinstance(args, ExistsArgs):
            return self._resolve_route(subject, args, evaluation, case_id, evidence, parser_version)
        if isinstance(subject, BgpPeerIdentity) and isinstance(args, EqualsArgs):
            # 当前没有支持 BGP peer 会话状态的只读能力，也没有定义该类证据
            # 的 fact 结构；这里只声明“需要观测精确会话状态”，不虚构查询候选。
            need = EvidenceNeed(
                need_id="bgp_peer.session_state",
                role=RequirementRole.MANDATORY,
                evidence_kind="BGP_PEER_SESSION_STATE",
                reason="Observe the exact peer session state in the applicable context.",
            )
            return EvidenceRequirementPlan(
                positive_proof_needs=[need],
                negative_proof_needs=[need],
                missing_needs=[need],
                unresolved_reason="No supported read provides peer session-state evidence.",
            )
        raise ContractViolation(f"no evidence requirement contract for {claim.predicate.value}")

    def _resolve_route(
        self,
        subject: BgpRouteIdentity,
        args: ExistsArgs,
        evaluation: EvaluationContext,
        case_id: str,
        evidence: Iterable[EvidenceRecord],
        parser_version: str | None,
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

        - 只支持精确前缀，不支持分页、多前缀或前缀范围查询；
        - 只支持 `_ROUTE_SELECTION_CONTRACTS` 中已定义证明条件的 selection；
        - 不判定正反证据之间的冲突，联合一致性留给 Checker。

        Args:
            subject: 已校验的 BGP 路由对象身份。
            args: 已校验的 `EXISTS` 参数。
            evaluation: 本次验证上下文 $\chi$。
            case_id: 当前 Case 标识。
            evidence: 可复用的证据记录集合。
            parser_version: 可选目标解析器版本约束。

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
        # Γ 只对 selected 定义了证据语义；即使某个能力支持 any，也不能因此
        # 把按 selected 语义采集的证据复用于 any。
        if args.selection not in _ROUTE_SELECTION_CONTRACTS:
            return EvidenceRequirementPlan(
                positive_proof_needs=[witness],
                negative_proof_needs=[absence],
                missing_needs=[witness, absence],
                unresolved_reason=f"No route evidence contract covers selection={args.selection}.",
            )

        capability = self._route_capability()
        if parser_version is None and capability is not None:
            parser_version = capability.parser_version

        satisfied: dict[str, list[str]] = {}
        prefix = str(subject.prefix)
        domain = subject.domain
        for record in evidence:
            if (
                # 只接受运行状态观测；显式配置不能证明 Loc-RIB 中实际存在。
                record.origin is not EvidenceOrigin.OBSERVED_STATE
                or record.coverage.domain != domain
                or record.fact.get("prefix") != prefix
                or assess_applicability(
                    record,
                    evaluation,
                    case_id=case_id,
                    subject_key=domain,
                    parser_version=parser_version,
                )
                is not EvidenceApplicability.APPLICABLE
            ):
                continue
            present = record.fact.get("present")
            # 严格区分 JSON 布尔值：1/0 或字符串 "true"/"false" 不是有效事实。
            if present is True:
                satisfied.setdefault(witness.need_id, []).append(record.evidence_id)
            elif present is False and can_prove_absence(record.coverage, domain):
                satisfied.setdefault(absence.need_id, []).append(record.evidence_id)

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

        query_options, reason = self._route_query(
            subject, evaluation, parser_version, capability, witness, absence
        )
        return EvidenceRequirementPlan(
            positive_proof_needs=[witness],
            negative_proof_needs=[absence],
            missing_needs=[witness, absence],
            query_options=query_options,
            unresolved_reason=reason,
        )

    def _route_capability(self) -> BgpRouteCapability | None:
        r"""获取并类型检查 BGP 路由能力。

        未注册 `READ_BGP_ROUTE`，或注册对象不是 `BgpRouteCapability` 时返回
        `None`。此时仍可能复用已有证据，但无法生成新的路由查询候选。

        Returns:
            已注册的 BGP 路由能力；不可用时返回 `None`。
        """
        try:
            capability = self._capabilities.get(READ_BGP_ROUTE)
        except UnsupportedCapability:
            return None
        return capability if isinstance(capability, BgpRouteCapability) else None

    @staticmethod
    def _route_query(
        subject: BgpRouteIdentity,
        evaluation: EvaluationContext,
        parser_version: str | None,
        capability: BgpRouteCapability | None,
        witness: EvidenceNeed,
        absence: EvidenceNeed,
    ) -> tuple[list[EvidenceQueryOption], str | None]:
        r"""为路由存在性检查构造受支持的只读查询候选。

        **约束**

        1. **固定目标时间不提供 live 查询**：如果 $\chi$ 指定了历史时间点，
           当前 live 能力无法保证读到的就是该瞬间的状态，因此不生成候选。
        2. **能力必须存在**：没有 `READ_BGP_ROUTE` 时只能依赖已有证据。
        3. **版本必须对齐**：能力声明的解析器版本与目标 `parser_version`
           一致，语义模型版本与 `evaluation.checker_model_version` 一致。
        4. **负向证明能力决定查询能服务哪些需求**：只有
           `negative_proof = CLOSED_WORLD` 的能力，才能把 absence 需求放入
           同一精确前缀查询；`OPEN_WORLD` 或 `UNKNOWN` 只能服务正向见证。
        5. **一条查询可同时服务两个方向**：精确前缀查询的结果若命中，则是
           witness；若为空且覆盖完整且闭域，则是 absence。

        Args:
            subject: 已校验的 BGP 路由对象身份。
            evaluation: 本次验证上下文 $\chi$。
            parser_version: 目标解析器版本。
            capability: 已注册的 BGP 路由能力，可能为 `None`。
            witness: 正向见证需求。
            absence: 反向缺失证明需求。

        Returns:
            二元组 `(query_options, reason)`：查询候选列表，以及无法生成
            候选或某方向不可满足时的说明。
        """
        if evaluation.target_time is not None:
            return [], "The live route capability cannot read a fixed target timestamp."
        if capability is None:
            return [], "No supported capability can read the exact selected route."
        if (
            capability.parser_version != parser_version
            or capability.semantic_model_version != evaluation.checker_model_version
        ):
            return [], "The route capability does not match the target parser or semantic model."

        need_ids = [witness.need_id]
        if capability.negative_proof is NegativeProofStatus.CLOSED_WORLD:
            need_ids.append(absence.need_id)
            reason = None
        else:
            # 查询仍可支持正向见证，但不能据此建立“不存在”的反向依据。
            reason = (
                "The read capability cannot establish absence: "
                f"negative_proof={capability.negative_proof.value}."
            )
        option = EvidenceQueryOption(
            operation=capability.operation,
            device=subject.device,
            scope=ReadScope(vrf=subject.vrf, afi_safi=subject.afi_safi, table=subject.table),
            args={"prefix": str(subject.prefix)},
            need_ids=need_ids,
        )
        return [option], reason
