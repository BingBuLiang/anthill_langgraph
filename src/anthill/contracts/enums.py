from enum import StrEnum


class CaseStatus(StrEnum):
    """运行任务生命周期状态。

    负责追踪整个根因分析任务（Case）的全局执行与调度生命周期。

    状态所属实体:
        运行任务（Case）。

    特别不能混同的事:
        Case `FAILED` 表示任务执行遭遇不可恢复的异常或框架故障，
        绝不意味着任何诊断假设为 `FALSE`。

    Attributes:
        CREATED: 任务已创建但尚未开始执行调度。
        RUNNING: 任务正在运行/诊断执行中。
        COMPLETED: 任务已正常执行完毕并产生诊断结论。
        ABSTAINED: 任务主动弃权（如因证据不足、置信度未达标或预算耗尽而无法得出确定结论）。
        FAILED: 任务执行异常失败（非假设证伪；Case `FAILED` 不意味着任何假设为 FALSE）。
    """

    CREATED = "CREATED"
    """任务已创建但尚未开始执行调度。"""

    RUNNING = "RUNNING"
    """任务正在运行/诊断执行中。"""

    COMPLETED = "COMPLETED"
    """任务已正常执行完毕并产生诊断结论。"""

    ABSTAINED = "ABSTAINED"
    """任务主动弃权（如因证据不足、置信度未达标或预算耗尽而无法得出确定结论）。"""

    FAILED = "FAILED"
    """任务执行异常失败（非假设证伪；Case `FAILED` 不意味着任何假设为 FALSE）。"""


class DiagnosisDecision(StrEnum):
    """General Diagnosis 阶段的结案/继续提议。

    通用诊断智能体在每个诊断周期产出的决策提议，指示是继续推进调查还是申请结案/弃权。

    状态所属实体:
        General Diagnosis 的结案/继续提议。

    特别不能混同的事:
        `CONCLUDE` 只是诊断阶段的提议，**不是** `CaseStatus.COMPLETED`；
        必须经过 Host Gate（宿主门禁/全局裁决）确认后方可真正结案。

    Attributes:
        CONTINUE: 提议继续深入诊断，需要下一跳动作进一步取证或验证。
        CONCLUDE: 提议结案（已定位根因或达到可信判断；需 Host Gate 审核确认，
            不能等同于 CaseStatus.COMPLETED）。
        ABSTAIN: 提议弃权（当前无法收敛且继续取证已无收益，提请 Host 决定是否中止）。
    """

    CONTINUE = "CONTINUE"
    """提议继续深入诊断，需要下一跳动作进一步取证或验证。"""

    CONCLUDE = "CONCLUDE"
    """提议结案（需经过 Host Gate 审核确认，不能等同于 CaseStatus.COMPLETED）。"""

    ABSTAIN = "ABSTAIN"
    """提议弃权（当前无法收敛且继续取证已无收益，提请 Host 裁决）。"""


class NextAction(StrEnum):
    """CONTINUE 后的下一跳动作类型。

    当诊断决策提议为 `CONTINUE` 时，明确指定后续要采取的具体调查方向。

    状态所属实体:
        `CONTINUE` 后下一跳。

    特别不能混同的事:
        `VERIFY`（验证已有假设）和 `REVISE_SCOPE`（调整/扩大调查范围）要严格区分；
        系统不自动允许扩域，必须审慎决策以避免搜索空间爆炸。

    Attributes:
        VERIFY: 对当前候选假设执行确定性验证或反证取证。
        REASSESS: 基于最新积累的证据，重新评估各假设的置信度与优先级排序。
        REVISE_SCOPE: 调整或扩展诊断观察的对象范围（严格受控，不自动允许扩域）。
        NONE: 无进一步动作（通常用于非 CONTINUE 决策或终止状态）。
    """

    VERIFY = "VERIFY"
    """对当前候选假设执行确定性验证或反证取证。"""

    REASSESS = "REASSESS"
    """基于最新积累的证据，重新评估各假设的置信度与优先级排序。"""

    SUBMIT_REASONING_UPDATE = "SUBMIT_REASONING_UPDATE"
    UPDATE_HYPOTHESES = "UPDATE_HYPOTHESES"
    UPDATE_CRITICAL_UNKNOWNS = "UPDATE_CRITICAL_UNKNOWNS"
    UPDATE_INTERPRETATIONS = "UPDATE_INTERPRETATIONS"
    UPDATE_QUESTION_DISPOSITIONS = "UPDATE_QUESTION_DISPOSITIONS"

    READ_NETWORK = "READ_NETWORK"
    READ_CLI = "READ_CLI"
    LOAD_SKILL = "LOAD_SKILL"
    INSPECT_EVIDENCE = "INSPECT_EVIDENCE"
    DELEGATE_SCOPING = "DELEGATE_SCOPING"
    REVISE_SCOPE = "REVISE_SCOPE"
    """调整或扩展诊断观察的对象范围（需与 VERIFY 严格区分，不自动允许扩域）。"""

    NONE = "NONE"
    """无进一步动作（通常用于非 CONTINUE 决策或终止状态）。"""


class HypothesisStatus(StrEnum):
    """候选根因假设的生命周期状态。

    负责追踪单个候选故障假设在整个诊断推导过程中的演进状态。

    状态所属实体:
        候选根因生命周期。

    特别不能混同的事:
        `REFUTED` 需有决定性反证，绝不是因为存在一个 `UNKNOWN` 证据就判定为证伪。

    Attributes:
        PROPOSED: 候选假设已提出，待进一步评估或排期验证。
        ACTIVE: 候选假设处于活跃验证状态，作为当前诊断焦点。
        DEPRIORITIZED: 候选假设被降级处理（因支持证据弱或有更高优先级假设，但未被证伪）。
        REFUTED: 候选假设已被决定性反证证伪（必须有决定性反证，不能因 UNKNOWN 判定）。
        RETIRED: 候选假设已退役不再跟进（例如因诊断域迁移或前提条件不再成立）。
    """

    PROPOSED = "PROPOSED"
    """候选假设已提出，待进一步评估或排期验证。"""

    ACTIVE = "ACTIVE"
    """候选假设处于活跃验证状态，作为当前诊断焦点。"""

    DEPRIORITIZED = "DEPRIORITIZED"
    """候选假设被降级处理（支持证据弱或有更高优先级假设，但未被证伪）。"""

    REFUTED = "REFUTED"
    """候选假设已被决定性反证证伪（需有决定性反证，绝不是有一个 UNKNOWN）。"""

    RETIRED = "RETIRED"
    """候选假设已退役不再跟进（如诊断域迁移或前提条件不再成立）。"""


class TruthValue(StrEnum):
    """单个断言或主张的真值判定。

    负责表示针对单个 Predicate/Claim 进行确定性检查的真值结果。

    状态所属实体:
        单个 Predicate/Claim 的确定性检查。

    特别不能混同的事:
        `UNKNOWN` 不等于 `FALSE`（证据不足不代表事实不存在）；
        `INCONSISTENT` 不等于低概率（表示多源冲突或时序矛盾，不是概率高低）。

    Attributes:
        TRUE: 确定为真（已有明确充分的肯定证据支持）。
        FALSE: 确定为假（已有明确充分的否定证据证伪）。
        UNKNOWN: 证据不足，无法确定真假（注意：UNKNOWN 绝不等于 FALSE）。
        INCONSISTENT: 证据矛盾/冲突（多源冲突或时序不一致；注意：INCONSISTENT 绝不等于低概率）。
    """

    TRUE = "TRUE"
    """确定为真（已有明确充分的肯定证据支持）。"""

    FALSE = "FALSE"
    """确定为假（已有明确充分的否定证据证伪）。"""

    UNKNOWN = "UNKNOWN"
    """证据不足，无法确定真假（注意：UNKNOWN 绝不等于 FALSE）。"""

    INCONSISTENT = "INCONSISTENT"
    """证据冲突或时序不一致（表示存在矛盾，绝不等于低概率）。"""


class AssertionPolarity(StrEnum):
    """原子断言的极性语义。

    表示一个声明断言是正向事实主张还是负向否定主张。

    状态所属实体:
        原子断言的否定语义。

    特别不能混同的事:
        否定语义应通过 `NEGATIVE` 极性结合基础谓词来表达，
        不要额外造一个诸如 `NOT_EXISTS` 之类的谓词。

    Attributes:
        POSITIVE: 正向肯定断言（主张某事实或关系存在/成立）。
        NEGATIVE: 负向否定断言（主张某事实或关系不存在/不成立；不要额外造 NOT_EXISTS 谓词）。
    """

    POSITIVE = "POSITIVE"
    """正向肯定断言（主张某事实或关系存在/成立）。"""

    NEGATIVE = "NEGATIVE"
    """负向否定断言（主张某事实不存在/不成立；不要额外造 NOT_EXISTS 谓词）。"""


class ObservationStatus(StrEnum):
    """工具实际执行状态。

    底层数据采集工具或探针执行过程的物理执行结果。

    状态所属实体:
        工具实际执行。

    特别不能混同的事:
        超时（`TIMED_OUT`）、未授权（`PERMISSION_DENIED`）或报错都是执行层异常，
        绝不能等同于网络语义层面的“没有路由”或“对象不存在”。

    Attributes:
        SUCCEEDED: 工具执行成功，正常产出采集输出。
        FAILED: 工具执行失败（发生系统、通信或运行时异常）。
        TIMED_OUT: 工具执行超时（执行层超时，绝不代表“没有路由”或对象不存在）。
        PERMISSION_DENIED: 权限不足或鉴权被拒（执行层权限问题，绝不代表配置或状态不存在）。
        UNSUPPORTED: 目标设备或环境不支持该采集能力。
    """

    SUCCEEDED = "SUCCEEDED"
    """工具执行成功，正常产出采集输出。"""

    FAILED = "FAILED"
    """工具执行失败（发生系统、通信或运行时异常）。"""

    TIMED_OUT = "TIMED_OUT"
    """工具执行超时（超时属于工具执行异常，绝不代表“没有路由”）。"""

    PERMISSION_DENIED = "PERMISSION_DENIED"
    """权限不足或鉴权被拒（未授权绝不代表目标对象不存在）。"""

    UNSUPPORTED = "UNSUPPORTED"
    """目标设备或环境不支持该采集能力。"""


class EvidenceReadStatus(StrEnum):
    """面向目标的取证结果状态。

    反映针对某次具体诊断目标所进行的数据读取与证据抽取质量。

    状态所属实体:
        面向某次目标的取证结果。

    特别不能混同的事:
        工具底层执行成功（`ObservationStatus.SUCCEEDED`），
        取证结果也可能因为数据截断或信息不完整而被判定为 `INCOMPLETE`。

    Attributes:
        ACQUIRED: 证据已完整获取，能充分满足该目标的取证要求。
        INCOMPLETE: 证据读取不完整（工具成功也可能 INCOMPLETE，如字段缺失或数据截断）。
        BLOCKED: 取证动作被依赖条件、门禁或策略阻断。
        UNSUPPORTED: 当前目标或协议不支持所需取证项。
        UNKNOWN: 取证结果状态未知。
        ERROR: 取证过程解析或处理发生错误。
    """

    ACQUIRED = "ACQUIRED"
    """证据已完整获取，能充分满足该目标的取证要求。"""

    INCOMPLETE = "INCOMPLETE"
    """证据读取不完整（工具成功也可能 INCOMPLETE，如发生截断或信息缺失）。"""

    BLOCKED = "BLOCKED"
    """取证动作被依赖条件、门禁或策略阻断。"""

    UNSUPPORTED = "UNSUPPORTED"
    """当前目标或协议不支持所需取证项。"""

    UNKNOWN = "UNKNOWN"
    """取证结果状态未知。"""

    ERROR = "ERROR"
    """取证过程解析或处理发生错误。"""


class CoverageCompleteness(StrEnum):
    """对象域或查询的覆盖完整度。

    表示对某个特定网络对象域、拓扑范围或查询扫描的覆盖程度。

    状态所属实体:
        某个对象域/查询覆盖。

    特别不能混同的事:
        局部结果（`PARTIAL`）可作为存在性的正向见证，
        但负向推导（断言“不存在”）必须要求完全覆盖（`COMPLETE`）的闭域语义。

    Attributes:
        COMPLETE: 完全覆盖（指定范围内所有相关对象均已完整扫描/采集）。
        PARTIAL: 部分覆盖（仅采集到局部对象；局部结果可作为正向见证，负向要求闭域）。
        UNKNOWN: 覆盖完整度未知。
    """

    COMPLETE = "COMPLETE"
    """完全覆盖（指定范围内所有相关对象均已完整扫描/采集）。"""

    PARTIAL = "PARTIAL"
    """部分覆盖（局部结果可作为正向见证，负向推导要求闭域完全覆盖）。"""

    UNKNOWN = "UNKNOWN"
    """覆盖完整度未知。"""


class NegativeProofStatus(StrEnum):
    """否定推导能力状态。

    指示在当前推理上下文中，是否允许根据“未观察到（Not Observed）”作出否定事实推导。

    状态所属实体:
        能否根据“未观察到”作否定推导。

    特别不能混同的事:
        完整度（`CoverageCompleteness`）和闭域推导语义（`NegativeProofStatus`）
        是不同维度的概念，不是同一个字段。

    Attributes:
        CLOSED_WORLD: 闭域假定生效（在该域内“未观察到”即可严格推导为“不存在”）。
        OPEN_WORLD: 开域假定（信息不完全，“未观察到”绝不能直接推导为“不存在”）。
        UNKNOWN: 否定推导上下文或语义未知（完整度和闭域语义不是一个字段）。
    """

    CLOSED_WORLD = "CLOSED_WORLD"
    """闭域假定生效（在该域内“未观察到”即可严格推导为“不存在”）。"""

    OPEN_WORLD = "OPEN_WORLD"
    """开域假定（信息不完全，“未观察到”绝不能直接推导为“不存在”）。"""

    UNKNOWN = "UNKNOWN"
    """否定推导上下文或语义未知（完整度和闭域语义不是一个字段）。"""


class PrefixQuerySemantics(StrEnum):
    """BGP 路由前缀查询的语义维度（决定“看到什么”以及“没看到意味着什么”）。

    上游查询对象（`READ_BGP_ROUTE`）必须显式声明本次查询的语义；语义进入
    证据覆盖域（Coverage Domain），因此不同语义的证据**不能**互相顶替。

    Attributes:
        EXACT_PREFIX: 只观测“目标前缀本身”是否在表中。空结果（闭域+完整）只能
            证明“该前缀自身缺席”，不能证明“没有覆盖它的更大前缀”。
        COVERING_PREFIXES: 观测“所有覆盖目标前缀的路由”（目标 ⊆ 路由）。空结果
            （闭域+完整）证明“没有任何前缀覆盖目标”，可回答宿主/目标可达性。
        LONGEST_PREFIX_MATCH: 观测“覆盖目标前缀的最长（最具体）前缀”。唯一确定
            数据面选路结果；注意最长匹配前缀缺席不代表覆盖集合为空。
        MORE_SPECIFIC_PREFIXES: 观测“严格更具体于目标前缀的路由”（路由 ⊂ 目标）。
            空结果只证明“目标下没有更具体路由”，不证明目标自身缺席。
        FULL_TABLE: 观测整张 Loc-RIB 表。可回答任意前缀的相对关系问题；覆盖完整度
            由表是否全量读回决定。
    """

    EXACT_PREFIX = "exact_prefix"
    """只观测目标前缀本身是否在表中。"""

    COVERING_PREFIXES = "covering_prefixes"
    """观测所有覆盖目标前缀的路由（目标 ⊆ 路由）。"""

    LONGEST_PREFIX_MATCH = "longest_prefix_match"
    """观测覆盖目标前缀的最长（最具体）前缀。"""

    MORE_SPECIFIC_PREFIXES = "more_specific_prefixes"
    """观测严格更具体于目标前缀的路由（路由 ⊂ 目标）。"""

    FULL_TABLE = "full_table"
    """观测整张 Loc-RIB 表。"""


class EvidenceValidity(StrEnum):
    """证据的时效有效性。

    指示某项 Evidence 在当前选定的推理上下文或时间切片中是否依然有效可用。

    状态所属实体:
        Evidence 在选定上下文中的有效性。

    特别不能混同的事:
        旧 Evidence 变为 `INVALID` 后仍完整保留历史以供追溯与审计，
        只是不适用于当前轮次的诊断推理。

    Attributes:
        VALID: 证据在当前推理上下文中有效且适用。
        INVALID: 证据已失效或不适用于当前上下文（旧 Evidence 仍保留历史，只是不适用当前推理）。
    """

    VALID = "VALID"
    """证据在当前推理上下文中有效且适用。"""

    INVALID = "INVALID"
    """证据已失效（旧 Evidence 仍保留历史记录供审计，只是不适用当前推理）。"""


class EvidenceOrigin(StrEnum):
    """证据属性值的数据来源途径。

    追踪证据所承载的值究竟源自何种渠道，以决定其置信度与适用边界。

    状态所属实体:
        值从哪儿来。

    特别不能混同的事:
        协议规范或缺省规则所做的默认推导（`DEFAULT_DERIVED`），
        绝不能被当成网络设备上的显式配置（`EXPLICIT_CONFIG`）。

    Attributes:
        EXPLICIT_CONFIG: 来自设备或系统的显式配置（如 running-config 明文声明）。
        OBSERVED_STATE: 来自设备运行时动态观测到的状态（如 RIB/FIB 路由表、动态邻居状态）。
        DEFAULT_DERIVED: 基于协议规范或缺省规则推导的值（默认推导不能当成显式配置）。

    **`DEFAULT_DERIVED` 的六条严格前置条件（P2-4）**

    只有**同时**满足以下六条，才允许把“某个字段实际上等于缺省/推导值”签发为
    `DEFAULT_DERIVED` 证据（参考设计 3.2 关口③ / L1-L5 “Effective State Normalization”）：

    1. **设备版本已知且适用**：默认行为随软件版本变化，必须有可用的设备/平台
       版本语义前提，才能谈“该版本的缺省行为”；
    2. **配置模式/视图已知**：缺省值的应用位置依赖配置模式（bgpd 视图、
       integrated-vtysh 视图、所属 section/VRF），模式未知则无默认可言；
    3. **可信默认行为模型前提成立**：必须登记一个受信的“协议规范/厂商语义”推导
       前提（如 `SemanticsProfile`），默认推导不能靠设想；
    4. **有确定性推导规则**：默认值必须来自可复用的缺省规则（协议规范或厂商语义），
       不能因为“没看到某行”就顺手编一个默认状态；
    5. **负向前提已闭合**：`OPEN_WORLD` 的配置读取看到“没有某条语句”**不能**证明
       该配置不存在，更不能据此触发默认推导；必须先有 `COMPLETE` + `CLOSED_WORLD`
       才不会把“没看到”误读成“未配置”；
    6. **显式标注来源**：产出时 `origin` 必须恒为 `DEFAULT_DERIVED`，消费方
       （route-map/策略检查）不得把它当作 `EXPLICIT_CONFIG` 或运行态事实。

    **当前实现边界（诚实推迟）**

    截至本 P2，src 内**没有任何 `DEFAULT_DERIVED` 生产者**：`DeviceConfigCapability`
    只在读到真实配置语句时签发 `EXPLICIT_CONFIG`，负向证明恒为 `OPEN_WORLD`
    （无法证明缺失），且没有登记任何可信缺省行为模型。因此六条前置无法同时成立，
    本层**主动不产出** `DEFAULT_DERIVED`，把缺省推导的文件化推迟到 2-c 配置语义
    切片 + 可信默认模型装配之后，而不是用“缺失即默认”蒙混过去。
    """

    EXPLICIT_CONFIG = "EXPLICIT_CONFIG"
    """来自设备或系统的显式配置（如 running-config 明文声明）。"""

    OBSERVED_STATE = "OBSERVED_STATE"
    """来自设备运行时动态观测到的状态（如 RIB/FIB 表项、动态会话）。"""

    DEFAULT_DERIVED = "DEFAULT_DERIVED"
    """基于协议规范推导的默认值（默认推导绝不能当成显式配置）"""


class GoalStatus(StrEnum):
    """单个验证目标的执行状态。

    负责追踪一个具体验证目标（Verification Goal）的执行进度与收敛结果。

    状态所属实体:
        一个 Verification Goal 的结果。

    特别不能混同的事:
        单个验证目标的 `PARTIAL`（部分回答）仅代表该子目标未彻底收敛，
        绝不是整个 Case 级别的 `ABSTAIN`（弃权）。

    Attributes:
        PLANNED: 目标已规划，尚未开始执行。
        IN_PROGRESS: 目标正在执行取证与检查中。
        ANSWERED: 目标已获得充分证据并给出了明确回答。
        PARTIAL: 目标仅获得部分答案，未能彻底收敛（注意：PARTIAL 不是 Case 级 ABSTAIN）。
        BLOCKED: 目标因前置依赖未满足或权限限制而被阻断。
    """

    PLANNED = "PLANNED"
    """目标已规划，尚未开始执行。"""

    IN_PROGRESS = "IN_PROGRESS"
    """目标正在执行取证与检查中。"""

    ANSWERED = "ANSWERED"
    """目标已获得充分证据并给出了明确回答。"""

    PARTIAL = "PARTIAL"
    """目标仅获得部分答案（注意：PARTIAL 不是 Case 级 ABSTAIN）。"""

    BLOCKED = "BLOCKED"
    """目标因前置依赖未满足或权限限制而被阻断。"""


class ObjectType(StrEnum):
    """网络实体对象的类型。

    定义网络拓扑、配置与运行状态模型中各类对象的类型标识。

    状态所属实体:
        网络实体对象的类型。

    特别不能混同的事:
        不同对象类型的身份唯一键（Identity Key）定义各不相同，
        例如 `BGP_ROUTE` 的身份键包含前缀、掩码、VRF、RD 等，
        与 `VRRP_INSTANCE`（由接口与 VRID 确定）完全不同。

    Attributes:
        DEVICE: 一台具体的网络设备对象（身份键只有 `device`）。
        BGP_ROUTE: BGP 路由条目对象（身份键包含 prefix、length、vrf、rd 等）。
        BGP_PEER: BGP 对等体（邻居）会话对象。
        ROUTE_MAP_ENTRY: 路由策略节点（Route-Map / Routing Policy 规则项）对象。
        VRRP_INSTANCE: VRRP 虚拟路由器冗余协议实例对象（身份键不同于 BGP_ROUTE）。
        INTERFACE: 网络物理或逻辑接口对象（身份键包含 device 与接口名）。
        VLAN: 二层广播域标识对象（身份键 device + vlan_id）。
        IP_ROUTE: IP 路由表条目对象（zebra IP RIB / Linux FIB，身份键
            包含 device、vrf、afi_safi、table 与 prefix；不是 BGP 会话对象）。
    """

    DEVICE = "DEVICE"
    """一台具体的网络设备；身份键只有 `device`，不代表它的任何接口。"""

    BGP_ROUTE = "BGP_ROUTE"
    """BGP 路由条目对象（身份键不同于 VRRP_INSTANCE）。"""

    BGP_PEER = "BGP_PEER"
    """BGP 对等体（邻居）会话对象。"""

    ROUTE_MAP_ENTRY = "ROUTE_MAP_ENTRY"
    """路由策略节点（Route-Map / Routing Policy 规则项）对象。"""

    ROUTING_POLICY = "ROUTING_POLICY"
    """路由策略整体对象；区别于其中的单个 ROUTE_MAP_ENTRY。"""

    PREFIX_LIST = "PREFIX_LIST"
    """设备上具名的前缀列表。"""

    VRRP_INSTANCE = "VRRP_INSTANCE"
    """VRRP 实例对象（身份键由接口和 VRID 确定，不同于 BGP_ROUTE）。"""

    INTERFACE = "INTERFACE"
    """网络物理或逻辑接口对象。"""

    VLAN = "VLAN"
    """二层 VLAN 广播域标识对象；不是接口，不表示任何转发状态。"""

    IP_ROUTE = "IP_ROUTE"
    """IP 路由表条目对象（zebra IP RIB / Linux FIB）。

    与 `BGP_ROUTE` 不同：它描述"这台设备的转发/路由表里是否存在（或缺失）
    某条前缀"，不携带 BGP 邻居、AS_PATH 或选路视图信息。它的表选择子取值
    ``ip_rib``（zebra 的 RIB）与 ``fib``（Linux 主路由表），用于回答
    "路由是否已进入路由表/转发平面"，从而与 BGP 各视图解耦。
    """


class BgpPeerState(StrEnum):
    """BGP 邻居在**观测**中的会话状态。

    状态所属实体:
        一次邻居枚举观测中某个邻居的会话状态。

    特别不能混同的事:
        本枚举是**观测域**，不是断言属性域。L3 的 `BgpSessionState` 只列 RFC 4271
        有限状态机里的状态，用于 Claim 的属性取值；本枚举多一个 `DELETED`——它是
        设备在邻居被删除后短暂报告的标记，不是 FSM 状态。把 `DELETED` 塞进 FSM
        会污染断言取值域；把观测硬映射回 FSM 又会丢掉“这个邻居正在消失”这一事实。

        状态值只说明“设备现在这样报告”，不证明邻居曾经建立过会话，也不证明对端
        可达：`ESTABLISHED` 是会话层面的观测，不是转发平面的连通性结论。

    Attributes:
        IDLE: 初始状态，拒绝所有入向连接。
        CONNECT: 等待 TCP 连接建立。
        ACTIVE: TCP 连接未能建立，正在重试。
        OPEN_SENT: TCP 已建立，已发送 OPEN 报文。
        OPEN_CONFIRM: 已收到对端 OPEN 并发送 KEEPALIVE。
        ESTABLISHED: 会话已建立，可交换 UPDATE。
        DELETED: 设备报告该邻居刚被删除（短暂标记，不是 FSM 状态）。
    """

    IDLE = "Idle"
    """初始状态，拒绝所有入向连接。"""

    CONNECT = "Connect"
    """等待 TCP 连接建立。"""

    ACTIVE = "Active"
    """TCP 连接未能建立，正在重试。"""

    OPEN_SENT = "OpenSent"
    """TCP 已建立，已发送 OPEN 报文。"""

    OPEN_CONFIRM = "OpenConfirm"
    """已收到对端 OPEN 并发送 KEEPALIVE。"""

    ESTABLISHED = "Established"
    """会话已建立，可交换 UPDATE。"""

    DELETED = "Deleted"
    """设备报告该邻居刚被删除（短暂标记，不是 FSM 状态）。"""


class PredicateName(StrEnum):
    """声明 Checker 要检查的语义谓词类型。

    用于声明断言检查器（Checker）在验证时所要判定的语义关系。

    状态所属实体:
        声明 Checker 要检查什么。

    特别不能混同的事:
        在 Registry 中声明某个谓词，仅代表知识模型契约层支持该谓词，
        并不等于底层已经实现了对应的 Checker 或具备相应的采集 Capability。

    Attributes:
        EXISTS: 存在性谓词（检查指定实体对象是否存在）。
        EQUALS: 相等性谓词（检查对象属性是否等于预期值）。
        IN_SET: 集合归属谓词（检查属性值是否属于指定枚举或集合）。
            **枚举预留，未注册 Checker**，不得显示为可用（T01 标注）。
        COMPARE: 数值或关系比较谓词（如大于、小于、范围等关系比较）。
            **枚举预留，未注册 Checker**，不得显示为可用（T01 标注）。
        RELATION_EXISTS: 关系存在性谓词（检查两实体间是否存在指定拓扑或依赖关系）。
            **枚举预留，未注册 Checker**，不得显示为可用（T01 标注）。
        SET_CONTAINS: 集合包含谓词（检查集合型属性是否包含特定元素）。
            **枚举预留，未注册 Checker**，不得显示为可用（T01 标注）。
        POLICY_EVALUATES_TO: 策略求值谓词（检查策略对特定输入的判定结果；
            Registry 声明 ≠ 已实现 Checker/Capability）。
    """

    EXISTS = "EXISTS"
    """存在性谓词（检查指定实体对象是否存在）。"""

    EQUALS = "EQUALS"
    """相等性谓词（检查对象属性是否等于预期值）。"""

    IN_SET = "IN_SET"
    """集合归属谓词（检查属性值是否属于指定枚举或集合）。

    **状态：枚举预留。** `build_first_registry()` 未注册本谓词，也没有对应
    Checker；使用它只会得到 `InvalidClaim`。见 `verification/predicates.py`
    顶部的能力状态表。
    """

    COMPARE = "COMPARE"
    """数值或关系比较谓词（如大于、小于、范围比较等）。

    **状态：枚举预留。** 同 `IN_SET`，未注册、无 Checker。
    """

    RELATION_EXISTS = "RELATION_EXISTS"
    """关系存在性谓词（检查两实体间是否存在指定拓扑或依赖关系）。

    **状态：枚举预留。** 未注册、无 Checker。它的落地依赖“配置依赖关系”
    的真实生产者（`ROUTE_MAP_BOUND_TO_PEER` 等，见 T14）。
    """

    SET_CONTAINS = "SET_CONTAINS"
    """集合包含谓词（检查集合型属性是否包含特定元素）。

    **状态：枚举预留。** 同 `IN_SET`，未注册、无 Checker。
    """

    POLICY_EVALUATES_TO = "POLICY_EVALUATES_TO"
    """策略求值谓词（Registry 声明 ≠ 已实现 Checker / Capability）。

    **状态：已注册且有 Checker，但运行时缺注入。** Checker 需要
    `SemanticsProfile`；当前 Host 以空 profile 表构造，实际返回
    `SEMANTIC_PROFILE_UNCONFIRMED`（见 T01/T11）。
    """


class BudgetResource(StrEnum):
    """资源预算维度。

    定义诊断与验证过程中受到配额限制与计量管控的各种资源维度。

    状态所属实体:
        资源维度。

    特别不能混同的事:
        Token、网络读取、验证步数、扩域次数等各自具有不同的物理成本与边界，
        绝不能加总成一个无意义的综合整数，必须分别独立计量与管控。

    Attributes:
        NETWORK_READ: 对网络设备的采集或读取操作次数（网络 I/O 成本）。
        LLM_CALL: 对大型语言模型（LLM）的单次请求调用次数。
        LLM_TOKEN: 语言模型调用的 Token 消耗量。
        VERIFY_STEP: 执行假设验证的独立步骤数。
        SCOPE_PIVOT: 诊断调查范围发生轴转/扩域的次数（各维度不可加成一个整数）。
    """

    EVIDENCE_ACCESS = "EVIDENCE_ACCESS"
    ARCHIVE_SCAN_BYTES = "ARCHIVE_SCAN_BYTES"
    MODEL_RAW_BYTES = "MODEL_RAW_BYTES"

    NETWORK_READ = "NETWORK_READ"
    """对网络设备的采集或读取操作次数（网络 I/O 成本）。"""

    LLM_CALL = "LLM_CALL"
    """对大型语言模型（LLM）的单次请求调用次数。"""

    LLM_TOKEN = "LLM_TOKEN"
    """语言模型调用的 Token 消耗量。"""

    VERIFY_STEP = "VERIFY_STEP"
    """执行假设验证的独立步骤数。"""

    SCOPE_PIVOT = "SCOPE_PIVOT"
    """诊断调查范围发生轴转/扩域的次数（Token、网络读取、验证步数不能加成一个整数）。"""


class ConfigSection(StrEnum):
    r"""设备配置读取的切片范围选择（Step 2-a 契约）。

    Attributes:
        ALL: 整机集成配置（``show running-config``，通过 vtysh 读取，集成视图）。
        BGP: BGP daemon 专属配置（``show running-config bgp``，
            通过 ``vtysh -d bgpd`` 读取，bgpd 视图）。
    """

    ALL = "all"
    """整机集成配置。"""

    BGP = "bgp"
    """BGP daemon 专属配置。"""



class TargetTimeSemantics(StrEnum):
    r"""`EvaluationContext` 的目标时间语义（$\mu^{time}$）。

    该枚举是**验证方声明**，不是证据字段：调用方按 Claim 语义选择如何把
    `target_time` / `target_time_end` 解释成一个目标时间条件。`assess_applicability`
    只据此做时间**对齐**；“在一段窗口内持续成立”的充分性属于 Checker/需求，
    不能靠这里的选择凭空获得。

    Attributes:
        CURRENT: 按当前快照验证（`target_time=None` 的默认含义）；不做精确时间约束。
        AT_INSTANT: 精确瞬态；证据采集时间必须与 `target_time` 完全一致。
        WITHIN_WINDOW: 证据在 `[target_time, target_time_end]` 内被观测即可对齐。
        HOLDS_THROUGHOUT: 主张事实在整个 `[target_time, target_time_end]` 内持续；
            需要显式连续性依据（如覆盖整窗的查询 + 稳定 Epoch），否则对齐保持
            `UNKNOWN`。
        COEXISTENT: 用于联合判定两个事实在同一瞬态共存（如 VRRP 双主）；
            单条对齐按窗口内观测处理，真正的共存由联合作用域裁决。
    """

    CURRENT = "CURRENT"
    AT_INSTANT = "AT_INSTANT"
    WITHIN_WINDOW = "WITHIN_WINDOW"
    HOLDS_THROUGHOUT = "HOLDS_THROUGHOUT"
    COEXISTENT = "COEXISTENT"
