r"""发现候选的契约：把 Context Need 转成受约束的调查方向，而不是直接生成查询。

**为什么需要这一层**

需求（“CE 上有哪些 BGP 邻居？”）与查询（`READ_BGP_ROUTE(prefix=...)`）之间不是
一对一映射。中间必须回答三个问题：

\[
N_t \xrightarrow{\text{能力匹配}} \text{Discovery Candidates}
\xrightarrow{\text{Host 准入}} q_t .
\]

1. 现有能力里有没有**能提供这类缺失信息**的操作；
2. 该操作需要的参数能不能从已确认的对象身份里补齐；
3. 补齐之后的目标是否在授权与足迹之内。

本模块只固定第 1、2 步的**结果形状**，不执行查询、不做预算判断、不写任何记录。
第 3 步的准入（授权、足迹、预算）由 `anthill.case.discovery_planning` 与 P3-B 的
Host Admission 完成。

**两个刻意分开的概念**

| 概念 | 回答的问题 | 谁拥有 |
| --- | --- | --- |
| `DiscoveryIntent` | 这类信息**属于哪种观测** | 能力声明 |
| `DiscoveryPlanStatus` | 这次规划**卡在哪一步** | 规划结果 |

把两者混成一个枚举，会让“没有这种能力”和“有这种能力但缺参数”都退化成同一个
“不可用”，下游无法判断是该注册能力、还是该先补对象身份。

**缺参数不是错误**

`DiscoveryCandidate.unbound_parameters` 显式列出无法确定的参数。规划**不**为它们
填入猜测值：缺 `peer` 就不发查询，缺设备身份就先做对象发现。把“猜一个地址试试”
写进代码，等于用一次可能越权的读取换一个不可追溯的结果。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel


class DiscoveryIntent(StrEnum):
    r"""一次只读能力能够提供的观测种类。

    能力声明自己的 `discovery_intents`；需求按类型声明自己需要哪种观测。两者
    相交才构成一个候选。空集合表示“这项能力不能用于发现”——例如
    `READ_BGP_ROUTE` 需要精确前缀，它只能检验已知前缀，不能枚举对象。

    Attributes:
        OBJECT_INVENTORY: 枚举设备 / 实例，用于确定对象身份。
        ADJACENCY_LISTING: 枚举邻接（物理或已报告），用于确认连接关系。
        LOGICAL_BINDING_LISTING: 枚举逻辑绑定（VRRP 实例挂载、BGP 邻居配置）。
        CONFIG_REFERENCE_LISTING: 枚举配置引用（策略绑定、引用关系）。
        PROTOCOL_STATE_LISTING: 枚举协议运行状态（会话、计时器、角色）。
    """

    OBJECT_INVENTORY = "OBJECT_INVENTORY"
    ADJACENCY_LISTING = "ADJACENCY_LISTING"
    LOGICAL_BINDING_LISTING = "LOGICAL_BINDING_LISTING"
    CONFIG_REFERENCE_LISTING = "CONFIG_REFERENCE_LISTING"
    PROTOCOL_STATE_LISTING = "PROTOCOL_STATE_LISTING"


class DiscoveryPlanStatus(StrEnum):
    r"""一次发现规划停在哪一步。

    | 取值 | 含义 | 下一步 |
    | --- | --- | --- |
    | `ALREADY_ANSWERED` | 当前上下文已足以回答需求 | 直接提交 `resolve_context_need()` |
    | `OPTIONS_AVAILABLE` | 至少一项候选参数齐全且被准入 | 交给 Host 预留预算后执行 |
    | `NO_SUPPORTED_CAPABILITY` | 已注册能力里没有能提供这类观测的操作 | 需要注册能力，不是重试 |
    | `NO_DETERMINISTIC_NEED` | 这类需求没有确定性发现标准 | 交回 Scoping / General Diagnosis |
    | `MISSING_OBJECT_IDENTITY` | 有能力，但目标设备无法确定 | 先做对象发现 |
    | `MISSING_PARAMETERS` | 有能力，但除设备外还有参数无法补齐 | 先取得该参数，禁止猜测 |
    | `OUT_OF_SCOPE_TARGET` | 目标设备不在当前足迹内 | 先扩域，不能借空范围绕过 |
    | `UNAUTHORIZED_TARGET` | 目标设备不在可读授权内 | 需要授权变更 |

    `OUT_OF_SCOPE_TARGET` 与 `UNAUTHORIZED_TARGET` 分开，是因为处理方式不同：
    前者由 Host 决定是否扩域，后者必须改任务契约。
    """

    ALREADY_ANSWERED = "ALREADY_ANSWERED"
    OPTIONS_AVAILABLE = "OPTIONS_AVAILABLE"
    NO_SUPPORTED_CAPABILITY = "NO_SUPPORTED_CAPABILITY"
    NO_DETERMINISTIC_NEED = "NO_DETERMINISTIC_NEED"
    MISSING_OBJECT_IDENTITY = "MISSING_OBJECT_IDENTITY"
    MISSING_PARAMETERS = "MISSING_PARAMETERS"
    OUT_OF_SCOPE_TARGET = "OUT_OF_SCOPE_TARGET"
    UNAUTHORIZED_TARGET = "UNAUTHORIZED_TARGET"


class DiscoveryCandidate(StrictModel):
    r"""一项候选发现行动 $c=(o,i,d,\beta,\mu)$。

    **不变量**

    1. **参数不重叠**：`bound_parameters` 与 `unbound_parameters` 的键不相交；
    2. **键值非空**：参数名与已绑定的值都必须非空，空值会被适配器当成“没给”；
    3. **可执行性由参数完整性与设备身份共同决定**：

       \[
       \operatorname{Actionable}(c)
       \iff \mu=\varnothing\ \land\ d\neq\bot .
       \]

       设备身份不是“操作参数”，但它是每一次读取的必要前提：没有确定的目标设备，
       任何能力都发不出请求。把它排除在可执行性之外，会让“缺设备”的候选看起来
       只差一次调用，从而被交给准入层去构造一个没有 `device` 的请求。

    Attributes:
        operation: 候选使用的只读操作标识。
        intent: 该操作提供的观测种类。
        target_device: 已确定的目标设备；`None` 表示设备身份仍是缺口。
        bound_parameters: 已从现有上下文补齐的参数。
        unbound_parameters: 仍缺的操作参数名；为空表示参数齐全。
    """

    operation: str = Field(min_length=1)
    intent: DiscoveryIntent
    target_device: str | None = None
    bound_parameters: dict[str, str] = Field(default_factory=dict)
    unbound_parameters: tuple[str, ...] = ()

    @model_validator(mode="after")
    def parameters_are_disjoint_and_nonempty(self) -> Self:
        r"""参数集合必须互不重叠且取值非空（见类文档不变量 1、2）。"""
        if any(not key.strip() for key in self.bound_parameters):
            raise ValueError("bound parameter names must be non-blank")
        if any(not value.strip() for value in self.bound_parameters.values()):
            raise ValueError("bound parameter values must be non-blank")
        if any(not name.strip() for name in self.unbound_parameters):
            raise ValueError("unbound parameter names must be non-blank")
        if len(set(self.unbound_parameters)) != len(self.unbound_parameters):
            raise ValueError("unbound parameter names must be unique")
        overlap = sorted(set(self.bound_parameters) & set(self.unbound_parameters))
        if overlap:
            raise ValueError(
                "a parameter cannot be both bound and unbound: " + ", ".join(overlap)
            )
        return self

    @property
    def actionable(self) -> bool:
        r"""参数是否齐全且设备身份已确定：$\mu=\varnothing\land d\neq\bot$。

        可执行也仍需 Host 准入（授权、足迹与预算）。
        """
        return not self.unbound_parameters and self.target_device is not None


class DiscoveryPlan(StrictModel):
    r"""一次需求到发现方向的规划结果。

    **它不执行任何东西**

    计划可以包含可执行候选，但不含请求身份、不含预算预留、不含执行结果。真正的
    查询由 Host 在准入之后构造 `ReadRequest` 并交给 Gateway。

    Attributes:
        need_id: 被规划的需求身份。
        case_id: 所属 Case；与需求一致。
        status: 规划停在哪一步。
        candidates: 匹配到的候选（含参数未补齐的），按操作标识排序，便于复现。
        detail: 供人工复核的一句话说明。
    """

    need_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    status: DiscoveryPlanStatus
    candidates: tuple[DiscoveryCandidate, ...] = ()
    detail: str = ""

    @model_validator(mode="after")
    def options_require_an_actionable_candidate(self) -> Self:
        r"""`OPTIONS_AVAILABLE` 必须真的有一项可执行候选（见类文档语义表）。"""
        if self.status is DiscoveryPlanStatus.OPTIONS_AVAILABLE and not any(
            candidate.actionable for candidate in self.candidates
        ):
            raise ValueError(
                "OPTIONS_AVAILABLE needs at least one candidate with complete parameters"
            )
        return self

    @property
    def actionable(self) -> tuple[DiscoveryCandidate, ...]:
        r"""参数齐全、设备身份已确定，且已通过足迹与授权过滤的候选。"""
        return tuple(candidate for candidate in self.candidates if candidate.actionable)

    @property
    def next_action(self) -> DiscoveryCandidate | None:
        r"""排序后的第一项可执行候选；没有则返回 `None`。

        这只是**确定性排序**（按操作标识），不是选择策略：收益、成本与预算的取舍
        属于 P3-B 的 Host Admission。把它写成“最优选择”会让调用方误以为系统已经
        在比较候选。
        """
        options = sorted(self.actionable, key=lambda candidate: candidate.operation)
        return options[0] if options else None


__all__ = [
    "DiscoveryCandidate",
    "DiscoveryIntent",
    "DiscoveryPlan",
    "DiscoveryPlanStatus",
]
