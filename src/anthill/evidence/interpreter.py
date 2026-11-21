r"""将成功且作用域对齐的观测转换为带版本的网络事实。

本模块只保留与协议无关的解释骨架：

- 校验观测与请求身份一致；
- 把执行失败映射为取证状态，绝不冒充网络事实；
- 调用已注册能力的 `interpret_payload` 获得结果 Schema 与查询语义；
- 统一绑定 `evidence_id`、`observation_id`、Case、采集时间与版本。

协议相关的响应模型、作用域复核、正负事实推导由 `ReadCapability` 契约
提供，解释器不再按 BGP 分支硬编码。
"""

from pydantic import ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import EvidenceReadStatus, ObservationStatus
from anthill.contracts.errors import (
    ContractViolation,
    ObservationProcessingError,
    UnsupportedCapability,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import (
    BgpRouteEntry,
    BgpRouteResponse,
    CapabilityRegistry,
)

# 兼容旧的导入路径；权威定义在 `anthill.network.capabilities`。
__all__ = [
    "BgpRouteEntry",
    "BgpRouteResponse",
    "InterpretationResult",
    "ObservationInterpreter",
]


class InterpretationResult(StrictModel):
    r"""观测解释与证据提炼阶段的复合判定结果。

    当一次观测由于缺少闭域保证（例如部分覆盖下未观察到路由）而无法形成确定性证据时，
    本对象依然能暴露其取证状态（如 `INCOMPLETE`）与 `Coverage` 上下文供上层调度决策。

    Attributes:
        status: 取证语义状态（`ACQUIRED`、`INCOMPLETE`、`BLOCKED`、`UNSUPPORTED`、`ERROR`）。
        coverage: 本次观测所具备的覆盖元数据声明（若解析成功）。
        records: 本次观测提炼出的有效 `EvidenceRecord` 元组。
    """

    status: EvidenceReadStatus
    coverage: Coverage | None = None
    records: tuple[EvidenceRecord, ...] = ()


class ObservationInterpreter:
    r"""原始网络观测到结构化证据的通用解释与锚定器（L2 Observation Interpreter）。

    **形式化流程（设计文档 3.1 & 3.2 节）**

    \[
    \operatorname{InterpretObservation}(o_i, q_i, M_t) \to (\mathcal E_i, \mathcal K_i, r_i)
    \]

    解释器负责践行设计文档 3.2 节所要求的**四个解释关口**：

    1. **执行与解析完整性（Execution & Parsing Integrity）**：
       校验观测与请求身份一致性（`matches_request`）；若网关执行异常（`PERMISSION_DENIED`、
       `UNSUPPORTED`、超时或失败），将其映射为取证层状态（`BLOCKED`、`ERROR` 等），
       绝对不将执行失败当作网络事实。

    2. **意图特异完整性与负向证明门禁（Intent-Specific Completeness & Absence Proof）**：
       本关口的具体语义由能力契约实现：能力必须复核响应作用域与请求作用域，
       并在空结果时检查 `can_prove_absence`；解释器只消费能力返回的
       `EvidenceReadStatus` 与 `Coverage`，不替能力猜测缺失含义。

    3. **有效状态归一化（Effective State Normalization）**：
       能力通过 `interpret_payload` 把观测内容转换为规范化事实草稿；
       解释器不再硬编码任何协议字段。

    4. **上下文锚定（Contextual Anchoring）**：
       解释器为能力返回的事实草稿绑定来源观测标识（`observation_id`）、
       精确主体键、覆盖范围（`Coverage`）以及带有物理时间戳与 Epoch 的
       版本锚点（`VersionAnchor`），并补充**能力指纹**（`capability`）、
       解析器/语义模型版本。指纹让下游能找回同一个能力去解释这份 `fact`，
       而不必靠主体键前缀猜协议。

    **职责边界**

    - 能力回答“这次回显意味着什么事实”；
    - 解释器回答“这条事实来自哪次观测、属于哪个 Case、绑定哪个版本”；
    - Checker 回答“这条事实是否足以裁决 Claim”。
    """

    def __init__(self, capabilities: CapabilityRegistry) -> None:
        self._capabilities = capabilities

    def interpret(
        self, request: ReadRequest, observation: ObservationRecord
    ) -> tuple[EvidenceRecord, ...]:
        r"""将一条观测记录转换为由其支撑的结构化证据记录元组。

        Args:
            request: 发起查询的原始请求。
            observation: 网关返回的观测记录。

        Returns:
            提炼出的有效 `EvidenceRecord` 元组；若无法生成证据则返回空元组。
        """
        return self.interpret_result(request, observation).records

    def interpret_result(
        self, request: ReadRequest, observation: ObservationRecord
    ) -> InterpretationResult:
        r"""执行完整的四个关口解释流程，返回包含取证状态与覆盖上下文的复合结果。

        Args:
            request: 发起查询的原始请求。
            observation: 网关返回的观测记录。

        Returns:
            结构化的 `InterpretationResult`。

        Raises:
            ObservationProcessingError: 当观测与请求错位、适配器载荷结构损坏或超出指定作用域时。
        """
        if not observation.matches_request(request):
            raise ObservationProcessingError(observation.observation_id, "request mismatch")
        if observation.status is not ObservationStatus.SUCCEEDED:
            status = {
                ObservationStatus.PERMISSION_DENIED: EvidenceReadStatus.BLOCKED,
                ObservationStatus.UNSUPPORTED: EvidenceReadStatus.UNSUPPORTED,
            }.get(observation.status, EvidenceReadStatus.ERROR)
            return InterpretationResult(status=status)
        if observation.error_code is not None:
            raise ObservationProcessingError(observation.observation_id, "unexpected tool error")

        try:
            capability = self._capabilities.get(request.operation)
        except UnsupportedCapability as exc:
            raise ObservationProcessingError(
                observation.observation_id, "no registered capability"
            ) from exc
        if not observation.payload:
            return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE)

        try:
            result = capability.interpret_payload(request, observation.payload)
        except (ContractViolation, ValidationError) as exc:
            # 能力契约要求显式失败；这里保留能力给出的原因，便于定位越界或
            # Schema 不匹配，而不是把解析失败静默成“没有对象”。
            raise ObservationProcessingError(observation.observation_id, str(exc)) from exc

        if result.evidence is None:
            return InterpretationResult(status=result.status, coverage=result.coverage)

        draft = result.evidence
        record = EvidenceRecord(
            evidence_id=f"ev:{observation.observation_id}:{capability.evidence_kind}",
            observation_id=observation.observation_id,
            case_id=observation.case_id,
            subject_key=draft.subject_key,
            fact=draft.fact,
            coverage=draft.coverage,
            version=VersionAnchor(
                observed_at=observation.collected_at,
                config_epoch=draft.config_epoch,
                state_epoch=draft.state_epoch,
            ),
            origin=draft.origin,
            # 能力指纹必须在这里绑定：`fact` 的键空间由能力定义，只有记下
            # “谁产出的”才能让消费方找回同一个能力去解释/展示它。
            capability=capability.operation,
            parser_version=capability.parser_version,
            semantic_model_version=capability.semantic_model_version,
        )
        return InterpretationResult(
            status=result.status, coverage=draft.coverage, records=(record,)
        )
