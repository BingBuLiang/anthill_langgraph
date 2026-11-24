r"""网络意图模型 $\widehat I_t$（设计 §2.6）：L1/L2 边界的极简意图记录。

**为什么需要它**

用户报告“这台防火墙不打算部署 NAT”属于**报告前提**（$\eta$ 的
`INTENT_ASSUMPTION`），但判断“某配置确实错误”还需要说明它**违反了哪个预期**。
L4/L5 依赖这个“预期行为”知识，而当前代码只有 $\eta$ 的自由文本、没有分层语义。

本模型把当前意图知识分成三层（对应 $\widehat I_t=(I^{explicit},I_t^{inferred},
I_t^{unknown})$）：

| 层级 | 含义 | 允许来源 |
| --- | --- | --- |
| `EXPLICIT` | 已有**可信**设计约束 | 仅 `HOST_DECLARED`（可信事实源） |
| `INFERRED` | 从报告、上下文或邻接推断的预期行为 | `USER_REPORT` / `AGENT_INFERENCE` / ... |
| `UNKNOWN` | 尚无法确定的意图条件（合法状态） | 任意 |

**六个核心概念必须各归其位，互不混同**

- `DiagnosisGoal`（$g$）：要解释哪些异常，不承载预期；
- `TaskPolicy`（$\pi$）：授权 / 排除 / 限制，是“能不能查”，不是“网络本应如何”；
- `ReportedContext`（$\eta$）：用户说了什么，**不含分层意图语义**；
- `NetworkIntent`（$\widehat I_t$）：对预期行为的**分层记录**，本模块；
- `Observation` / `Evidence`（$o_i/\mathcal E_t$）：设备 / 事实观测；
- `Claim` / `Hypothesis`（$\mathcal P_t/\mathcal H_t$）：命题与根因候选。

**三条硬规则**

1. `TaskContract` 保持冻结：意图是独立视图，**永不写回** $K_t$；
2. 用户报告**不会自动升级**成 `EXPLICIT`（本模型校验器强制：只有
   `HOST_DECLARED` 来源可以声明 `EXPLICIT`）；
3. Agent **可以提议** `INFERRED`，但**不能升级**为 `EXPLICIT`（同上，由同一
   校验器在构造时拒绝），`UNKNOWN` 是合法且可显式表达的中间态。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Self

from pydantic import StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class IntentLevel(StrEnum):
    r"""意图的分层表达；`UNKNOWN` 是合法状态，不是初始化失败。"""

    EXPLICIT = "EXPLICIT"
    """可信设计约束；只有 `HOST_DECLARED` 来源能声明。"""

    INFERRED = "INFERRED"
    """从报告 / 上下文 / 结构推断的预期行为；具备猜测成份，不具权威性。"""

    UNKNOWN = "UNKNOWN"
    """尚无法确定的意图条件。"""


class IntentOrigin(StrEnum):
    r"""意图依据的来源；来源决定能声明到哪一层。"""

    USER_REPORT = "USER_REPORT"
    """用户报告的设计意图；只能作为 `INFERRED`，不能自动升级为权威 `EXPLICIT`。"""

    AGENT_INFERENCE = "AGENT_INFERENCE"
    """Agent 依据上下文提出的推断；只能 `INFERRED`。"""

    TASK_POLICY = "TASK_POLICY"
    """来自核定策略的预期（例如“某个对象必须存在”）；仍属约束的投影，非权威事实。"""

    CONFIG_OBSERVATION = "CONFIG_OBSERVATION"
    """由已观测配置派生；是观测项目，不是权威设计约束。"""

    HOST_DECLARED = "HOST_DECLARED"
    """可信事实源显式声明；唯一可以声明 `EXPLICIT` 的来源。"""

    UNKNOWN = "UNKNOWN"


class IntentCategory(StrEnum):
    r"""预期行为的类型；`UNSPECIFIED` 表示未归类（合法）。

    类别只描述“这是哪类预期”，不决定真值：一条 `DEPLOYMENT` 断言仍然可能
    与观测到的配置矛盾，类别本身不证明对错。
    """

    UNSPECIFIED = "UNSPECIFIED"
    DEPLOYMENT = "DEPLOYMENT"
    """“某能力/对象按计划部署与否”，例如“不计划部署 NAT”。"""

    REDUNDANCY = "REDUNDANCY"
    """高可用 / 冗余预期，例如 VRRP 双主应当互斥。"""

    POLICY = "POLICY"
    """策略 / 转发行为预期。"""

    CAPACITY = "CAPACITY"
    """容量 / 资源预期。"""


class NetworkIntent(StrictModel):
    r"""一条意图记录。

    **不变量**

    1. 身份稳定：`intent_id` 在 Case 内稳定，修订不改写、只追加。
    2. 只有可信来源能声明 `EXPLICIT`（强制：`level == EXPLICIT` 时
       `origin` 必须是 `HOST_DECLARED`）；因此用户报告与 Agent 推断
       **不可能**升级成 `EXPLICIT`。
    3. `UNKNOWN` 是合法状态：允许显式记录“这里有意图问题但条件未知”。

    Attributes:
        intent_id: 稳定身份。
        level: 分层表达（`EXPLICIT` / `INFERRED` / `UNKNOWN`）。
        statement: 预期行为 / 约束的规范化描述。
        scope_refs: 该意图适用的对象引用；可为空（全局 / 待绑定）。
        category: 预期类型。
        origin: 依据来源。
        basis_refs: 到依据的引用（例如 `reported-context[i]`、策略字段名）。
        version: 意图陈述的版本标签；`None` 表示未声明。
        valid: 该意图在当前 Case 是否仍有效；失效仅表示不再适用，不表示被证伪。
    """

    intent_id: Identifier
    level: IntentLevel
    statement: Annotated[str, StringConstraints(min_length=1, max_length=1000)]
    scope_refs: tuple[ObjectRef, ...] = ()
    category: IntentCategory = IntentCategory.UNSPECIFIED
    origin: IntentOrigin = IntentOrigin.UNKNOWN
    basis_refs: tuple[Identifier, ...] = ()
    version: Identifier | None = None
    valid: bool = True

    @model_validator(mode="after")
    def explicit_requires_trusted_source(self) -> Self:
        if self.level is IntentLevel.EXPLICIT and self.origin is not IntentOrigin.HOST_DECLARED:
            raise ValueError(
                "EXPLICIT intent requires a trustable source: only HOST_DECLARED may be "
                "declared EXPLICIT; user reports and agent inferences stay INFERRED/UNKNOWN"
            )
        if self.level is IntentLevel.UNKNOWN and not self.statement.strip():
            raise ValueError("UNKNOWN intent must still state what is uncertain")
        if len(set(self.basis_refs)) != len(self.basis_refs):
            raise ValueError("basis_refs must be unique")
        return self
