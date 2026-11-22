r"""Host 管理的调查范围 $\rho_t$；这些记录不是授权凭证。

**两级范围模型**

动态调查范围回答“现在在查哪里”，它与“这一次查询被允许读什么”不是同一件事：

- 调查足迹 $\rho_t$：`InvestigationScope.observation_targets`，粒度为“设备 / 协议域”，
  由 Host 依据 $g,\eta,\pi$ 初始化，并随诊断扩域；
- 精确查询授权：`VerificationAssignment.granted_scope.targets`，粒度为
  “设备 + 选择器”，由 Host 针对单个 Goal 一次签发。

一个范围可以只声明“在 CE 上查 BGP”（精确目标为空），也可以枚举精确目标；
无论哪种形态，真正的读取许可仍要同时满足 `TaskContract` 与 Assignment。

**为什么精确目标可以是空的**

Symptom-Driven RCA 的起点是用户症状，而不是预设的 Claim Plan。初始化时通常只有
“哪些设备、哪些协议域值得看”，还谈不上“要验证哪一条 BGP 前缀”。因此
`targets=()` 表示该范围只声明了设备级足迹，Host 在签发 Goal 时才把精确目标
写进 `granted_scope`。这**不是**把 `None` 当通配符：`InvestigationTarget` 内部
的 `None` 仍然只匹配自身，精确比较规则不变。

**为什么足迹也可以是空的**

“内部某个业务系统无法访问外部服务，请排查原因”是合法的诊断任务，却没有任何
可以绑定的设备名。此时只有两种选择：拒绝建 Case，或把足迹放宽成“全部可读设备”。
后者更糟——它把一个**未知**的调查对象伪装成**已知**的授权集合，让后续每一条
设备级结论都建立在“反正都能读”的假设上。

因此 `observation_targets` 允许为空，但必须由 `readiness` 说明原因：空足迹的范围
是 `DISCOVERY_REQUIRED`，表示“有合法诊断目标，还缺可定位的对象”，此时
`admits()` 对任何目标都返回 `False`，空范围**不能**成为读取设备的旁路。

**为什么足迹非空也可能不就绪**

足迹回答“对象是谁”，不就绪回答“还能不能继续查”。两者不是一回事：已经定位到
Core_SW_01，但所有已装配能力都不支持该设备、预算耗尽、授权也不允许扩域时，
足迹依然非空，却没有任何合法的下一步。若契约要求“足迹非空 ⇒ `READY`”，这种
情况就无法表达，Host 只能要么假装可调查，要么伪造一个空足迹。

因此状态约束是**单向**的：`READY` 必须有对象，非空足迹不要求 `READY`。

**范围里也带着“待调查方向”**

除了足迹与精确目标，范围还记录两类**提议**：候选机制领域 $\Phi$
（`candidate_domains`）与上下文需求 $N$（`context_needs`）。它们来自
`ScopePrior`，经 Host 核定后写进范围，作用是告诉 General Diagnosis“值得先查哪类
机制、还缺什么上下文”，而不是宣布“故障就在那里”：

\[
\Phi\subseteq\text{directions},\qquad N\subseteq\text{open questions},\qquad
\Phi\cup N\ \not\subseteq\mathcal H_t\cup\mathcal E_t.
\]

因此范围里不保存它们的生命周期状态；`PENDING / RESOLVED / BLOCKED` 属于
Case Context（P2），不属于 $\rho_t$。
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Self

from pydantic import Field, field_validator, model_validator

from anthill.contracts.base import StrictModel


class ScopeReadiness(StrEnum):
    r"""范围是否已经可以开展设备级调查。

    **为什么状态必须显式**

    空足迹本身没有歧义，歧义在于“空的下一步是什么”。把这件事写成状态，
    Host 才能拒绝“状态是空的、却当成可执行”的调用：

    | 状态 | 含义 | 下一步 |
    | --- | --- | --- |
    | `READY` | 已经有具体调查对象，且当前存在可用的调查手段 | 可以进入 General Diagnosis |
    | `DISCOVERY_REQUIRED` | 有合法诊断目标，缺可定位对象或调查上下文 | 先做对象发现或上下文调查 |
    | `BLOCKED` | 当前授权 / 能力 / 预算下没有合法的下一步 | 报告阻塞，必要时请求补充信息 |

    **状态不由足迹单独决定**

    只有 `READY` 受足迹约束（不能为空）；足迹非空**不**意味着 `READY`：已定位到
    设备却缺少可用能力、预算或合法发现路径时，状态应为 `BLOCKED`。因此本枚举
    表达的是“能不能继续查”，而不是“有没有对象”。

    `BLOCKED` 与 `DISCOVERY_REQUIRED` 的区别是**能不能推进**：前者表示当前授权与
    能力下没有合法路径，后者表示只是还没有定位到对象。空足迹首先应是
    `DISCOVERY_REQUIRED`；只有进一步确认无法合法完成发现时，才转为 `BLOCKED`。
    两者都必须说明原因（`InvestigationScope.readiness_detail`），否则就只是给
    范围换了个名字。`BLOCKED` 只描述范围受阻，**不**等于整个 Case 必须 `ABSTAIN`。
    """

    READY = "READY"
    DISCOVERY_REQUIRED = "DISCOVERY_REQUIRED"
    BLOCKED = "BLOCKED"


class InvestigationTarget(StrictModel):
    r"""一个具体的“打算查看哪里”的精确目标；`None` 表示**未指定**，不是“任意”。

    **为什么要覆盖全部已注册对象的身份键**

    目标授权是**精确匹配**（`matches_exactly()` 逐字段比较，未指定只匹配未指定）。
    因此目标模型必须能表达对象身份里的每一个身份键；否则一个**完整合法**的对象
    身份会因为“目标里没有这个字段”而无法构造目标，调用方只能得到一个 `None`，
    最终被误判成 `OUT_OF_GRANTED_SCOPE` —— 看起来像越权，实际是模型表达力不足。

    身份键到目标字段的映射是**按对象类型显式定义**的，见
    `verification/objects.py::investigation_selectors()`：

    | `ObjectType` | 身份键 → 目标字段 |
    | --- | --- |
    | `DEVICE` | `device` |
    | `INTERFACE` | `name` → `interface` |
    | `BGP_ROUTE` | `vrf` / `afi_safi` / `table` / `prefix` |
    | `BGP_PEER` | `vrf` / `afi_safi` / `peer` |
    | `ROUTING_POLICY` | `vrf` / `afi_safi` / `stage` / `policy_name` |
    | `ROUTE_MAP_ENTRY` | `policy_name` / `sequence` |
    | `VRRP_INSTANCE` | `interface` / `vrid` / `family` |

    **`INTERFACE.name → interface` 是唯一映射，不额外引入 `name` 字段**

    `INTERFACE` 的身份键叫 `name`，但目标里表示“同一件事”的字段叫 `interface`。
    如果为了省事在目标里再加一个 `name`，同一个概念就会有两个字段，且
    `name` 在别的对象类型里没有意义（`BGP_ROUTE` 没有 `name`）。所以映射只做
    一次改名，并限定在 `INTERFACE` 上。

    **类型不做“随手转换”**

    `vrid`、`sequence` 是整数身份键，这里保持整数并沿用与身份一致的取值约束
    （`vrid ∈ [1, 255]`、`sequence > 0`）；不自动补默认值，也不把它们静默降级成
    字符串。缺身份键时应在对象 schema 层报 `IncompleteObjectIdentity`，由调用方
    走对象发现，而不是在这里猜一个接口名或 VRID。

    **表达成功不等于授权**

    Schema 能表达某个目标，**不代表** Host 自动授予读取资格：授权仍由
    `VerificationAssignment.granted_scope` 与 `InvestigationScope.admits()` 决定。
    """

    device: str = Field(min_length=1)
    vrf: str | None = None
    afi_safi: str | None = None
    stage: str | None = None  # e.g. bgp_import, bgp_export
    table: str | None = None  # e.g. adj_rib_in_pre_policy
    peer: str | None = None
    prefix: str | None = None
    path_ref: str | None = None
    policy_name: str | None = Field(default=None, min_length=1)
    # INTERFACE 对象的 identities.name，映射到本字段（唯一改名点）。
    interface: str | None = Field(default=None, min_length=1)
    # VRRP_INSTANCE 的整数身份键；取值约束与身份模型一致。
    vrid: int | None = Field(default=None, ge=1, le=255)
    # VRRP_INSTANCE 的地址族（"ipv4" / "ipv6"），与已注册身份一致。
    family: str | None = None
    # ROUTE_MAP_ENTRY 的整数身份键；取值约束与身份模型一致。
    sequence: int | None = Field(default=None, gt=0)

    @field_validator("family")
    @classmethod
    def _normalize_family(cls, value: str | None) -> str | None:
        r"""与身份模型使用同一套地址族归一化规则。

        身份侧的 `IPFamily` 会把 `IPv4`、`ipv4-unicast` 等都归一成 `ipv4`/`ipv6`。
        目标侧若照抄原始字面量，同一条 VRRP 实例会出现 `"IPv4" != "ipv4"` 的
        假不匹配——精确匹配本身没错，错的是两边没走同一套规范化。
        """
        if value is None:
            return None
        normalized = value.strip().lower().replace("-", "_")
        if normalized in ("ipv4_unicast", "ipv6_unicast"):
            return normalized[:4]
        return normalized

    def matches_exactly(self, target: "InvestigationTarget") -> bool:
        """Match each selector dimension. An unspecified dimension matches only itself."""
        return all(
            getattr(self, field) == getattr(target, field)
            for field in InvestigationTarget.model_fields
        )


class CandidateDomain(StrEnum):
    r"""候选故障机制领域 $\Phi$ 的取值；描述“值得查哪类机制”，不是故障结论。

    **与相邻概念的区别**

    | 概念 | 回答的问题 | 例子 |
    | --- | --- | --- |
    | `protocol_domains` | 涉及哪些协议 / 网络技术？ | `bgp`、`vrrp`、`vlan` |
    | `CandidateDomain` | 哪些网络机制领域值得优先调查？ | `ROUTE_PROPAGATION` |
    | `Hypothesis`（L4） | 哪个具体故障机制可能解释异常？ | CE 的入向 route-map 拒绝该前缀 |

    因此

    \[
    \Phi_0\neq\mathrm{protocol\_domains},
    \qquad
    \Phi_0\neq\mathcal H_0.
    \]

    取值刻意停在“机制领域”这一层：`ROUTING_POLICY` 是可以调查的方向，
    `BGP_IMPORT_POLICY_ERROR` 已经是具体故障解释了，属于 General Diagnosis。

    **不变量**

    成为候选域**不代表**已验证：它只说明“这里值得看”，
    不能因为 Host 接受了提议就标记成 `VERIFIED`。
    """

    CONNECTIVITY = "CONNECTIVITY"
    """宽泛的初始调查领域：只知道“某处不通”，还不知道涉及哪种机制。"""

    L2_CONNECTIVITY = "L2_CONNECTIVITY"
    """二层连通性：广播域、VLAN 承载、链路聚合等。"""

    INTERFACE_STATE = "INTERFACE_STATE"
    """接口 / 链路状态与物理层可用性。"""

    FIRST_HOP_REDUNDANCY = "FIRST_HOP_REDUNDANCY"
    """首跳冗余机制（VRRP / VRRP-E 等）的角色与状态。"""

    ROUTE_PROPAGATION = "ROUTE_PROPAGATION"
    """路由信息的产生与传播。"""

    ROUTING_POLICY = "ROUTING_POLICY"
    """路由策略（import / export / route-map）的作用范围。"""

    ROUTE_SELECTION_INSTALLATION = "ROUTE_SELECTION_INSTALLATION"
    """路由优选与下发到转发表的过程。"""

    FORWARDING = "FORWARDING"
    """转发表与数据面转发行为。"""


class ContextNeedKind(StrEnum):
    r"""上下文缺口 $N$ 的类型：系统还需要了解什么，才能更有效地调查。

    **不是 Claim，也不是请求**

    上下文需求描述“还缺哪类上下文”，不是一条可执行查询，也不是一个待验证断言：

    \[
    \text{ContextNeed}\neq\text{AtomicClaim},
    \qquad
    \text{ContextNeed}\neq\text{Gateway request}.
    \]

    具体用什么操作去取得它，属于后续 Context Discovery 的规划。
    """

    OBJECT_IDENTITY = "OBJECT_IDENTITY"
    """不知道实际设备、接口、邻居、VRID 等对象的身份。"""

    PHYSICAL_ADJACENCY = "PHYSICAL_ADJACENCY"
    """不知道哪些设备或接口在物理上相连。"""

    LOGICAL_RELATION = "LOGICAL_RELATION"
    """不知道 VLAN、VRF 或协议邻接之间的逻辑关系。"""

    CONFIG_DEPENDENCY = "CONFIG_DEPENDENCY"
    """不知道某项配置引用或依赖哪些对象。"""

    PROTOCOL_CONTEXT = "PROTOCOL_CONTEXT"
    """不知道当前相关协议实例及其适用范围。"""

    INTENT_CLARIFICATION = "INTENT_CLARIFICATION"
    """缺少判断配置是否符合预期所需的设计意图。"""


class NeedAnswerTarget(StrEnum):
    r"""一条需求的**精确回答目标**：同一类缺口下“什么材料才算回答”。

    **为什么类型还不够**

    `ContextNeedKind` 只说“缺哪一类上下文”。同一类缺口下至少有三个不同的问题，
    它们的材料相同、判据不同：

    | 问题 | 需要什么 |
    | --- | --- |
    | CE 上是否**有**可用的 BGP 邻居线索 | 一条身份完整的正向见证 |
    | CE 上的 BGP 邻居**清单** | 枚举覆盖 `COMPLETE` |
    | CE 上**没有** BGP 邻居 | 闭域负向证明（本版本不提供） |

    若三者共用 `LOGICAL_RELATION` 的默认判据，评估层只能二选一：一律要求完整
    枚举（发现永远开不了头），或一律接受单条见证（把“没找到”当“没有”）。
    因此需求可以携带一个**封闭枚举**里的回答目标：

    \[
    \operatorname{AnswerTarget}(n)\in\mathcal A\cup\{\bot\},
    \qquad |\mathcal A|<\infty .
    \]

    每个取值对应 `anthill.case.need_evaluation` 里一条固定判据；新增一种问题必须
    同时新增判据，评审点只有一个。`None` 表示沿用需求类型的默认条件，**不是**
    “任何材料都算”。

    **为什么不是“任意关系类型列表”**

    若允许提议方直接给出关系类型集合，提议就等于改写回答标准：一条
    `LOGICAL_RELATION` 可以自称只由 `REPORTED_CONNECTIVITY` 回答。命名目标把
    “问什么”与“怎么判”绑定在一起，提议方只能选择已有的问法。

    **边界**

    回答目标不授予能力、不指定工具、不改变范围与预算：它只参与“现有材料够不够”
    的判定。
    """

    BGP_PEER_LEAD = "BGP_PEER_LEAD"
    r"""至少一条可信的 BGP 邻居线索（$\exists$，不要求穷举）。

    判据：存在一条 `BGP_PEER_ON_DEVICE`，其宿主设备由对象线索唯一指定、来源为
    观测 / 检查器、端点身份完整，且至少有一条活动 Evidence。截断回显里已成功
    解析出的邻居条目仍然算正向见证——它证明“这个邻居被报告过”，不证明“邻居
    清单完整”，也不证明会话 `Established`。
    """


class CandidateDomainProposal(StrictModel):
    r"""一条候选机制领域提议，必须带来源理由与关联症状。

    **为什么不是裸字符串**

    `("ROUTE_PROPAGATION",)` 这样的元组无法回答“为什么把它列入调查方向”。
    Host 需要审查每条提议的相关性依据，因此要求：

    - `rationale`：这一领域与当前症状有什么关系；
    - `related_symptom_indices`：对应 `DiagnosisGoal.symptoms` 的下标。

    下标而不是症状 ID，是因为 `ReportedSymptom.symptom_id` 目前由解释器按顺序生成，
    先用下标把“关联关系”表达清楚；等症状身份稳定后再换成 ID 引用，
    避免同时维护两套身份。

    **不变量**

    1. **领域合法**：`domain` 必须属于 `CandidateDomain`。
    2. **理由非空**：不能只给一个类别了事。
    3. **至少关联一个症状**且下标不重复。
    4. **提议不是结论**：即使 Host 接受了这条提议，也只进入 $\Phi_0$，
       不进入 $\mathcal H_t$，更不构成 Evidence。
    """

    domain: CandidateDomain
    rationale: str = Field(min_length=1)
    related_symptom_indices: tuple[int, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_symptom_indices(self) -> Self:
        if any(index < 0 for index in self.related_symptom_indices):
            raise ValueError("related_symptom_indices must be non-negative")
        if len(set(self.related_symptom_indices)) != len(self.related_symptom_indices):
            raise ValueError("related_symptom_indices must be unique")
        return self


class ContextNeedProposal(StrictModel):
    r"""一条上下文缺口提议；描述“还缺什么上下文”，不描述“怎么查”和“查到没有”。

    **刻意缺失的字段**

    没有 `need_id` / `status` / `revision` / `evidence_refs` / `tool_operation`：

    - 身份与生命周期由 P2 的 Case Context 管理；
    - Evidence 引用必须来自可信材料，不能让 Agent 在提议里创造；
    - 具体工具与执行依赖属于 Context Discovery 的规划。

    P1 只到“经 Host 校验的提议工件”。

    **`answer_target` 不是查询语言**

    它只能取 `NeedAnswerTarget` 里的封闭值，用来表达“哪一类材料算回答”
    （存在性 / 完整枚举……）；不能写成关系类型集合，也不能借它指定工具或参数。
    省略它表示沿用需求类型的默认判据。

    **开放式提问**

    `question` 必须是可调查的问题，而不是预设故障成立的结论：

    - 可以：`Which VRRP instances and VRIDs correspond to the reported dual-master?`
    - 不可以：`Verify that Core_SW_01 trunk is misconfigured`

    后者把“疑似原因”写成了调查前提。这类语义判断不能只靠 Pydantic，
    Host 还要审查对象引用与症状关联是否真实存在。

    Attributes:
        kind: 缺口类型。
        question: 需要回答什么问题。
        purpose: 这个问题对当前 RCA 有什么价值。
        related_object_hints: 相关对象线索；允许暂时没有唯一身份。
        related_symptom_indices: 关联哪些报告症状；至少一个。
        answer_target: 精确回答目标；省略表示沿用需求类型的默认判据。
            `BGP_PEER_LEAD` 只要求“有一条可信邻居线索”，不要求穷举。
    """

    kind: ContextNeedKind
    question: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    related_object_hints: tuple[str, ...] = ()
    related_symptom_indices: tuple[int, ...] = Field(min_length=1)
    answer_target: NeedAnswerTarget | None = None

    @model_validator(mode="after")
    def unique_references(self) -> Self:
        if any(index < 0 for index in self.related_symptom_indices):
            raise ValueError("related_symptom_indices must be non-negative")
        if len(set(self.related_symptom_indices)) != len(self.related_symptom_indices):
            raise ValueError("related_symptom_indices must be unique")
        if any(not hint.strip() for hint in self.related_object_hints):
            raise ValueError("related_object_hints must not be blank")
        if len(set(self.related_object_hints)) != len(self.related_object_hints):
            raise ValueError("related_object_hints must be unique")
        return self


class ScopePrior(StrictModel):
    r"""Scoping Agent 给出的候选范围提示，不是范围，也不是授权。

    **位置**

    自然语言 Question 的完整解析不划算：确定性规则能覆盖的部分已经写进
    $(\hat g,\hat\pi_u,\hat\omega,\hat\eta)$，剩下的“这句话到底在说哪几台设备、
    哪个协议域、哪些机制值得查”交给 Scoping Agent。Agent 返回的正是本对象：

    \[
    \text{prior}\ \neq\ \rho_0,
    \qquad
    \rho_0=\operatorname{InitializeScope}(g,\eta,\pi,\text{prior}).
    \]

    因此本对象只是**输入建议**：

    - 设备名仍要与可信节点清单绑定，并与 `CanRead` 求交；未授权设备只能进入
      `frontier_targets`，不能因此获得读取权限；
    - `fault_search_targets` 仍要扣除 `excluded_fault_targets`；
    - 协议域只是“先看哪里”的提示，不证明存在对应 Checker 或 Capability；
    - 候选机制领域与上下文需求都只是调查方向，不构成假设，也不构成 Evidence。

    **三类建议回答不同的问题**

    | 字段 | 回答的问题 |
    | --- | --- |
    | `protocol_domains` | 涉及哪些协议 / 网络技术？ |
    | `candidate_domains` | 哪些网络机制领域值得优先调查？ |
    | `context_need_proposals` | 还缺哪类对象、关系与意图上下文？ |

    **本对象不能做的事**

    - 不能改 $\pi$：没有任何授权字段，多传一个未声明字段会因 `extra="forbid"` 失败；
    - 不能声明上下文需求已解决：这里没有 `status` / `evidence_refs`；
    - 不能改变 `ScopeReadiness`：就绪状态由 Host 依据对象、能力与预算判定。

    **不变量**

    \[
    \mathrm{fault\_search\_targets}\subseteq\mathrm{observation\_targets},
    \]

    不允许“建议把从未建议观察的设备认定为故障根因”；同一份提议里
    候选域不重复、上下文需求不重复，且两者都允许为空。

    Attributes:
        observation_targets: 建议纳入调查足迹的设备名候选。
        fault_search_targets: 建议允许故障归因的设备名候选；必须在观察候选内。
        protocol_domains: 建议优先关注的协议 / 功能域；可为空。
        candidate_domains: 建议优先调查的机制领域 $\Phi$；可为空。
        context_need_proposals: 建议补充的上下文需求 $N$；可为空。
        rationale: Agent 为什么给出这个范围；用于审计，不参与判定。
    """

    observation_targets: tuple[str, ...] = ()
    fault_search_targets: tuple[str, ...] = ()
    protocol_domains: tuple[str, ...] = ()
    candidate_domains: tuple[CandidateDomainProposal, ...] = ()
    context_need_proposals: tuple[ContextNeedProposal, ...] = ()
    rationale: str = ""

    @model_validator(mode="after")
    def fault_targets_stay_inside_observation(self) -> Self:
        if not set(self.fault_search_targets) <= set(self.observation_targets):
            raise ValueError("fault_search_targets must be inside observation_targets")
        if any(
            not value.strip()
            for value in (
                *self.observation_targets,
                *self.fault_search_targets,
                *self.protocol_domains,
            )
        ):
            raise ValueError("scope prior values must not be blank")
        return self

    @model_validator(mode="after")
    def unique_candidate_domains(self) -> Self:
        r"""同一份提议里不允许重复的候选机制领域。

        重复不是“更强的建议”：它会让下游对同一机制生成两份调查方向，
        却无法说明两者差别。上下文需求允许重复，由 Host 按 (kind, question)
        去重并记录，而不是让整份提议构造失败。
        """
        domains = [proposal.domain for proposal in self.candidate_domains]
        if len(set(domains)) != len(domains):
            raise ValueError("candidate_domains must not repeat a domain")
        return self


class InvestigationScope(StrictModel):
    r"""带版本、有边界的调查范围 $\rho_t$，由 Host 持有并签发。

    **形式化定义**

    \[
    \rho_t=(v_{\mathrm{contract}},
    D_{\mathrm{obs}},
    D_{\mathrm{fault}},
    \Pi,
    \Phi,
    N,
    F,
    T,
    r,
    \sigma_{\rho}),
    \]

    其中：

    - $v_{\mathrm{contract}}$ 是构建该范围所依据的任务契约版本；
    - $D_{\mathrm{obs}}$ 是当前调查足迹（`observation_targets`），可以为空；
    - $D_{\mathrm{fault}}\subseteq D_{\mathrm{obs}}$ 是允许作为故障归因的设备
      （`fault_search_targets`），已扣除 `excluded_fault_targets`；
    - $\Pi$ 是相关协议 / 功能域（`protocol_domains`），可以为空；
    - $\Phi$ 是候选机制领域（`candidate_domains`），可以为空；
    - $N$ 是上下文需求提议快照（`context_need_seeds`），可以为空；
      它**不是**需求的权威状态：身份、状态与版本由 `CaseContext` 持有，
      回答一条需求不会产生新的范围版本。
    - $F$ 是有关联但尚未纳入调查的对象（`frontier_targets`）；
    - $T$ 是精确目标集合（`targets`），可以为空；
    - $r$ 是范围修订号；
    - $\sigma_{\rho}$ 是范围就绪状态（`readiness`）。

    **不变量**

    1. **READY 必须有对象**：

       \[
       \sigma_{\rho}=\mathrm{READY}\Rightarrow D_{\mathrm{obs}}\neq\varnothing .
       \]

       反向**不成立**：足迹非空也可以处于 `BLOCKED`（对象已知，但当前授权、能力
       与预算下没有合法的下一步）。契约只禁止“可调查却没有对象”，不强制
       “有对象就必须可调查”，否则 Host 无法表达“走不下去”。
    2. **非就绪状态必须说明原因**：$\sigma_{\rho}\neq\mathrm{READY}$ 时
       `readiness_detail` 非空；$\sigma_{\rho}=\mathrm{READY}$ 时不携带说明。
    3. **故障目标受足迹约束**：$D_{\mathrm{fault}}\subseteq D_{\mathrm{obs}}$。
    4. **精确目标受足迹约束**：
       $\forall t\in T:\ t.\mathrm{device}\in D_{\mathrm{obs}}$。
    5. **精确目标唯一**：$T$ 中不存在完全相同的两个目标。
    6. **版本单调**：同一 Case 的新范围 $r'=r+1$，旧版本不被原地修改。
    7. **候选域与上下文需求是提议，不是事实**：$\Phi$ 与 $N$ 只说明“值得查哪里、
       还缺什么上下文”，它们既不是 $\mathcal H_t$，也不是 $\mathcal E_t$；
       范围内的 $N$ 是**不可变快照**，没有 `status`、没有身份、不会被原地更新。
       需求的生命周期属于 `CaseContext`（见 `anthill.contracts.context`），
       因此

       \[
       \Delta N_t\ \not\Rightarrow\ \Delta\rho_t .
       \]

       $\Phi$ 则**随范围版本演进**：新版本可以增补候选域，但不能因此声称某个机制
       已被验证。反过来，观测到一条网络关系不会自动改动 $\Phi$——关系是上下文，
       候选域是调查方向，两者的关联必须由提议与核定显式表达：

       \[
       \Delta\widehat T_t\ \not\Rightarrow\ \Delta\Phi_t .
       \]

    **判定 $\operatorname{Admits}(\rho,t)$**

    \[
    \operatorname{Admits}(\rho,t)\iff
    t.\mathrm{device}\in D_{\mathrm{obs}}
    \ \land\
    \bigl(T=\varnothing\ \lor\ \exists t'\in T:\ t'.\mathrm{matches\_exactly}(t)\bigr).
    \]

    也就是说：范围只声明足迹时，足迹内的对象都属于观察范围；一旦范围枚举了
    精确目标，精确比较就重新生效。该判定只是“是否在观察范围内”，
    不表示授权：读取还需 `TaskContract` 与 Assignment 同时允许。

    判定也**不**表示“还能继续查”：`BLOCKED` 的范围可以保留非空足迹，此时
    `admits()` 仍为 `True`，但 Host 不应据此外发查询或签发精确目标——
    签发前必须检查 `ready`。

    空足迹因此天然拒绝一切目标：

    \[
    D_{\mathrm{obs}}=\varnothing\Rightarrow
    \forall t:\ \neg\operatorname{Admits}(\rho,t).
    \]

    **特别不能混同的事**

    - `observation_targets` 不是读取白名单：设备可观测不等于 `CanRead`。
    - 空 `observation_targets` 不是“全部可读设备”：它是“还不知道查哪里”。
    - `fault_search_targets` 不是“疑似故障设备”：它只表示“允许把故障归因到这里”。
    - `protocol_domains` 不是能力声明：它不证明存在对应 Checker 或 Capability。
    - 空 `protocol_domains` 不是缺口：协议未知是合法的认知状态，它不阻止范围 `READY`。
    - `candidate_domains` 不是疑似故障：它只说明“这类机制值得看”，不是假设。
    - `context_need_seeds` 不是待验证断言：它描述“还缺什么上下文”，不是 Claim；
    - `context_need_seeds` 也不是需求登记处：回答与阻塞只写进 `CaseContext`。
    - `targets` 不是诊断结论：精确目标只说明“这一处值得看”，不说明它有问题。

    Attributes:
        scope_id: 范围标识；同一 Case 的不同版本可以有不同标识。
        case_id: 所属 Case。
        revision: 范围修订号 $r$，从 0 开始。
        targets: 精确目标集合 $T$；为空表示只声明设备级足迹。
        path_refs: 范围引用的路径集合；目标引用的路径必须在此声明。
        observation_targets: 调查足迹 $D_{\mathrm{obs}}$；为空表示尚未定位到对象。
        fault_search_targets: 允许故障归因的设备 $D_{\mathrm{fault}}$。
        protocol_domains: 相关协议 / 功能域 $\Pi$；可以为空。
        candidate_domains: 经 Host 校验的候选机制领域 $\Phi_t$；可以为空，
            随范围版本增补，不随关系视图自动变化。
        context_need_seeds: 经 Host 校验的上下文需求提议快照 $N_0$；可以为空。
            这里只有提议，没有身份与生命周期——它们属于 `CaseContext`。
        frontier_targets: 有关联但尚未纳入调查的对象 $F$。
        rationale: 为什么是这个范围；用于审计初始化与扩域理由。
        readiness: 就绪状态 $\sigma_{\rho}$；默认 `READY`。空足迹必须显式声明
            `DISCOVERY_REQUIRED` 或 `BLOCKED`，非空足迹也可以是 `BLOCKED`。
        readiness_detail: 非就绪状态的下一步 / 阻塞原因；`READY` 时为空。
        task_contract_revision: 构建该范围所依据的契约版本 $v$。
    """

    scope_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    revision: int = Field(strict=True, ge=0)
    targets: tuple[InvestigationTarget, ...] = ()
    path_refs: tuple[str, ...] = ()

    observation_targets: frozenset[str] = frozenset()
    fault_search_targets: frozenset[str] = frozenset()
    protocol_domains: frozenset[str] = frozenset()
    candidate_domains: tuple[CandidateDomainProposal, ...] = ()
    context_need_seeds: tuple[ContextNeedProposal, ...] = ()
    frontier_targets: frozenset[str] = frozenset()
    rationale: str = ""
    readiness: ScopeReadiness = ScopeReadiness.READY
    readiness_detail: str = ""
    task_contract_revision: int = Field(default=0, ge=0)

    @model_validator(mode="before")
    @classmethod
    def derive_device_footprint(cls, data: Any) -> Any:
        """从精确目标补齐设备足迹；未显式给出故障范围时默认等于足迹。"""
        if not isinstance(data, Mapping):
            return data
        values = dict(data)
        targets = values.get("targets") or ()
        if not values.get("observation_targets") and targets:
            devices: set[str] = set()
            for target in targets:
                device = (
                    target.device
                    if isinstance(target, InvestigationTarget)
                    else target.get("device")
                    if isinstance(target, Mapping)
                    else None
                )
                if isinstance(device, str) and device:
                    devices.add(device)
            values["observation_targets"] = frozenset(devices)
        if "fault_search_targets" not in values:
            values["fault_search_targets"] = values.get("observation_targets") or frozenset()
        return values

    @model_validator(mode="after")
    def validate_footprint(self) -> Self:
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("duplicate investigation targets")
        if any(not ref for ref in self.path_refs) or len(set(self.path_refs)) != len(
            self.path_refs
        ):
            raise ValueError("path_refs must be unique nonempty refs")
        for target in self.targets:
            if target.path_ref is not None and target.path_ref not in self.path_refs:
                raise ValueError("target.path_ref must be declared in scope.path_refs")
            if target.device not in self.observation_targets:
                raise ValueError("target device must be inside the observation footprint")
        if any(not device.strip() for device in self.observation_targets):
            raise ValueError("observation targets must not be blank")
        if not self.fault_search_targets.issubset(self.observation_targets):
            raise ValueError("fault search targets must be inside the observation footprint")
        self._validate_readiness()
        return self

    def _validate_readiness(self) -> None:
        r"""状态与说明必须一致（见类文档的不变量 1、2）。

        只做单向约束：`READY` 必须有对象且不携带说明，非 `READY` 必须说明原因。
        足迹与状态之间没有反向等价——`BLOCKED` 完全可以保留一个非空足迹。
        """
        if self.readiness is ScopeReadiness.READY:
            if not self.observation_targets:
                raise ValueError("a READY scope must observe at least one device")
            if self.readiness_detail.strip():
                raise ValueError("a READY scope carries no readiness detail")
            return
        if self.readiness_detail.strip() == "":
            raise ValueError(f"{self.readiness.value} scope needs a readiness_detail")

    def contains_exact_target(self, target: InvestigationTarget) -> bool:
        """Whether the exact target is enumerated in this scope (no wildcard semantics)."""
        return any(granted.matches_exactly(target) for granted in self.targets)

    def observes(self, device: str) -> bool:
        r"""设备是否在调查足迹内：$d\in D_{\mathrm{obs}}$。"""
        return device in self.observation_targets

    def admits(self, target: InvestigationTarget) -> bool:
        r"""判定 $\operatorname{Admits}(\rho,t)$：目标是否落在当前观察范围内。"""
        if target.device not in self.observation_targets:
            return False
        if not self.targets:
            return True
        return self.contains_exact_target(target)

    def permits_fault_target(self, device: str) -> bool:
        r"""设备是否允许作为故障归因目标：$d\in D_{\mathrm{fault}}$。"""
        return device in self.fault_search_targets

    @property
    def ready(self) -> bool:
        r"""$\sigma_{\rho}=\mathrm{READY}$：已经可以开展设备级调查。"""
        return self.readiness is ScopeReadiness.READY

    @property
    def devices(self) -> frozenset[str]:
        """Exact-target devices (empty for a device-level footprint)."""
        return frozenset(target.device for target in self.targets)


class ScopeExpansionRequest(StrictModel):
    r"""Agent 请求修订调查范围 $\rho_t\to\rho_{t+1}$；Host 决定是否接受。

    **修订不只等于扩域**

    P2-C1 之前，这份请求只能提议新设备；$\Phi_t$ 一旦写进范围就不再变化，
    于是“发现了新的机制方向”只能靠重建范围表达。现在请求可以只提议候选机制
    领域，也可以两者同时提议：

    | 请求内容 | 典型场景 | Host 的处理 |
    | --- | --- | --- |
    | 只有 `proposed_targets` | 需要读取新的设备 | 扩充足迹，扣权限后并入 |
    | 只有 `candidate_domains` | 已有足迹内出现新的调查方向 | 只改 $\Phi_t$，足迹不变 |
    | 两者都有 | 新方向依赖新设备 | 分别核定后一起提交 |

    因此“范围版本 +1”表示 $\rho_t$ 的**内容**发生了变化，而不是“一定读了新设备”。

    **显式基线版本**

    `base_revision` 必须等于 Host 当前范围的 `revision`。只比较 `scope_id` 不够：
    同一 Case 的各版本共用一个 `scope_id`，两份基于同一版本的请求若都按“当前版本”
    处理，后一份会悄悄覆盖前一份的候选域。基线不匹配时 Host 拒绝整份请求
    （`SCOPE_REVISION_MISMATCH`），由 Agent 重新读取当前范围后再提议。

    **它不是授权**

    请求里的设备仍要与 `CanRead` 求交，候选域仍要通过症状下标与去重审查。
    通过审查也只说明“可以作为调查方向”，不说明故障成立。

    Attributes:
        request_id: 请求身份。
        goal_id: 关联的诊断目标。
        case_id: 所属 Case；必须与当前范围一致。
        current_scope_ref: 提议所依据的范围标识。
        base_revision: 提议所依据的范围修订号；必须与当前版本相等。
        proposed_targets: 建议纳入足迹的设备级目标；可以为空。
        candidate_domains: 建议增补的候选机制领域 $\Delta\Phi$；可以为空。
        rationale: 为什么需要修订；非空，用于审计。
        supporting_evidence_refs: 支持这次修订的材料引用。
    """

    request_id: str = Field(min_length=1)
    goal_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    current_scope_ref: str = Field(min_length=1)
    base_revision: int = Field(strict=True, ge=0)
    proposed_targets: tuple[InvestigationTarget, ...] = ()
    candidate_domains: tuple[CandidateDomainProposal, ...] = ()
    rationale: str = Field(min_length=1)
    supporting_evidence_refs: tuple[str, ...] = ()

    @model_validator(mode="after")
    def has_something_to_revise(self) -> Self:
        r"""空请求不是“无操作”，而是没说清要改什么。"""
        if not self.proposed_targets and not self.candidate_domains:
            raise ValueError(
                "a scope revision needs new observation targets or candidate domains"
            )
        return self
