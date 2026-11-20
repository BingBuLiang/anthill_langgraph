"""Turn successful, scoped observations into versioned network facts."""

from pydantic import Field, ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    ObservationStatus,
)
from anthill.contracts.errors import (
    ContractViolation,
    ObservationProcessingError,
    UnsupportedCapability,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest
from anthill.evidence.coverage import can_prove_absence
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import (
    BgpRouteCapability,
    BgpRouteScope,
    CapabilityRegistry,
    RoutePrefix,
)


class BgpRouteEntry(StrictModel):
    r"""规范化的单条 BGP 路由条目。

    Attributes:
        prefix: 匹配的网络前缀。
    """

    prefix: RoutePrefix


class BgpRouteResponse(StrictModel):
    r"""适配器上报的 BGP 路由规范化输出载荷契约。

    包含实际查询覆盖的作用域、查询到的路由条目列表、覆盖完整度以及设备版本 Epoch。

    Attributes:
        scope: 适配器实际采集的 BGP 路由多维作用域。
        routes: 采集到的路由条目列表。
        completeness: 覆盖完整度（`COMPLETE`、`PARTIAL`、`UNKNOWN`）。
        config_epoch: 设备当前的配置 Epoch 标识。
        state_epoch: 设备当前的运行状态 Epoch 标识。
    """

    scope: BgpRouteScope
    routes: list[BgpRouteEntry]
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)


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
    r"""原始网络观测到结构化证据的解释与锚定器（L2 Observation Interpreter）。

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
       校验适配器返回的作用域与前缀是否与请求严格对齐；当路由为空（`present == False`）时，
       严格通过 `can_prove_absence(coverage, scope.domain)` 检验是否具备闭域完全覆盖。
       若不满足闭域契约（如 `PARTIAL` 覆盖或开域假定），绝不能断言路由不存在，
       必须返回 `EvidenceReadStatus.INCOMPLETE` 且不生成负向事实。

    3. **有效状态归一化（Effective State Normalization）**：
       将观测内容转换为规范化的事实载荷（`fact={"prefix": ..., "present": ...}`），
       并严格声明数据来源途径为 `EvidenceOrigin.OBSERVED_STATE`。

    4. **上下文锚定（Contextual Anchoring）**：
       为提炼出的证据绑定来源观测标识（`observation_id`）、精确主体键（`domain`）、
       覆盖范围（`Coverage`）以及带有物理时间戳与 Epoch 的版本锚点（`VersionAnchor`）。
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
                observation.observation_id, "no registered interpreter"
            ) from exc
        if not isinstance(capability, BgpRouteCapability):
            raise ObservationProcessingError(
                observation.observation_id, "no registered interpreter"
            )
        if not observation.payload:
            return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE)

        try:
            scope = capability.requested_scope(request)
            body = BgpRouteResponse.model_validate(observation.payload)
        except (ContractViolation, ValidationError) as exc:
            raise ObservationProcessingError(
                observation.observation_id, "invalid BGP route response or request"
            ) from exc

        if body.scope != scope or any(route.prefix != scope.prefix for route in body.routes):
            raise ObservationProcessingError(
                observation.observation_id, "response outside the exact route scope"
            )

        coverage = Coverage(
            domain=body.scope.domain,
            completeness=body.completeness,
            negative_proof=capability.negative_proof,
        )
        present = bool(body.routes)
        if not present and not can_prove_absence(coverage, scope.domain):
            return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE, coverage=coverage)

        record = EvidenceRecord(
            evidence_id=f"ev:{observation.observation_id}:bgp-route",
            observation_id=observation.observation_id,
            case_id=observation.case_id,
            subject_key=scope.domain,
            fact={"prefix": str(scope.prefix), "present": present},
            coverage=coverage,
            version=VersionAnchor(
                observed_at=observation.collected_at,
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
            ),
            origin=EvidenceOrigin.OBSERVED_STATE,
            parser_version=capability.parser_version,
            semantic_model_version=capability.semantic_model_version,
        )
        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return InterpretationResult(status=status, coverage=coverage, records=(record,))
