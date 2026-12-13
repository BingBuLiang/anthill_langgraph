"""网络预期及其可信来源。"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Self

from pydantic import StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.network.object_ref import ObjectRef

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
    """预期行为的分类，可保留未归类状态。"""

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
    """仅 HOST_DECLARED 可以声明 EXPLICIT。用户报告与推断保留原来源，失效不意味着证伪。"""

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
