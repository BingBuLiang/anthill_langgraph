r"""将成功且作用域对齐的观测转换为带版本的网络事实。

本模块只保留与协议无关的解释骨架：

- 校验观测与请求身份一致；
- 把执行失败映射为取证状态，绝不冒充网络事实；
- 调用已注册能力的 `interpret_payload` 获得结果 Schema 与查询语义；
- 统一绑定 `evidence_id`、`observation_id`、Case、采集时间与版本。

协议相关的响应模型、作用域复核、正负事实推导由 `ReadCapability` 契约
提供，解释器不再按 BGP 分支硬编码。

一次结构化状态观测可以派生多条事实草稿；配置读取只交付原文。对于携带源定位的
草稿，解释器仍绑定独立、稳定的 `evidence_id`：

- 非配置证据（无 `source_span`）保持历史公式 ``ev:{obs}:{kind}``；
- 携带 `source_span` 的配置证据按 Step 2 决定 6 的公式
  :math:`H(\mathrm{obs}, \mathrm{factKind}, \mathrm{sourceLocator},
  \mathrm{normalizedFact})` 计算；同一 Observation 重复解释同一片段得到
  相同 ID（幂等），不同片段即使描述同一主体也不碰撞。
"""

import hashlib
import json

from pydantic import ValidationError

from anthill.contracts.base import StrictModel
from anthill.evidence.status import (
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.evidence.errors import ObservationProcessingError
from anthill.network.errors import UnsupportedCapability
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.network.frr import READ_DEVICE_CONFIG
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.evidence.observation_records import ObservationRecord, observation_version_scope
from anthill.network.capabilities import (
    CapabilityEvidenceDraft,
    CapabilityRegistry,
    DeviceConfigCapability,
    ReadCapability,
)

__all__ = [
    "InterpretationResult",
    "ObservationInterpreter",
]


RAW_CLI_PARSER_VERSION = "raw-cli-v1"


class InterpretationResult(StrictModel):
    r"""观测解释与证据提炼阶段的复合判定结果。

    当一次观测由于缺少闭域保证（例如部分覆盖下未观察到路由）而无法形成确定性证据时，
    本对象依然能暴露其取证状态（如 `INCOMPLETE`）与 `Coverage` 上下文供上层调度决策。
    当一次观测本身执行失败（超时、被拒、不支持）时，本对象通过 `error_code`
    保留**原始工具错误码**（P2-3），不让诊断侧丢失“为什么没拿到证据”的物理原因；
    它说明“这次取证未获得预期结果”，**绝不**被解释成“路由不存在/对象缺失”。

    Attributes:
        status: 取证语义状态（`ACQUIRED`、`INCOMPLETE`、`BLOCKED`、`UNSUPPORTED`、`ERROR`）。
        coverage: 本次观测所具备的覆盖元数据声明（若解析成功）。
        records: 本次观测提炼出的有效 `EvidenceRecord` 元组。
        error_code: 来源观测的原始执行错误码（如 `TIMEOUT`、`PERMISSION_DENIED`、
            `OUTPUT_TRUNCATED`）；`None` 表示没有工具错误，不等于“证据充分”。
    """

    status: EvidenceReadStatus
    coverage: Coverage | None = None
    records: tuple[EvidenceRecord, ...] = ()
    error_code: str | None = None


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
    - 解释器回答“这条事实来自哪次观测、属于哪个 Case、绑定哪个版本”。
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
        if observation.raw_archive_status == "FAILED":
            return InterpretationResult(
                status=EvidenceReadStatus.ERROR, error_code=observation.raw_archive_error,
            )
        raw_config = request.operation == READ_DEVICE_CONFIG
        unparsed = (
            raw_config
            or observation.normalization_status == "NOT_ATTEMPTED"
            or (request.operation == READ_CLI and observation.normalization_error in {None, "RAW_CLI_UNPARSED"})
        )
        if unparsed:
            if observation.status is not ObservationStatus.SUCCEEDED:
                status = {
                    ObservationStatus.PERMISSION_DENIED: EvidenceReadStatus.BLOCKED,
                    ObservationStatus.UNSUPPORTED: EvidenceReadStatus.UNSUPPORTED,
                }.get(observation.status, EvidenceReadStatus.ERROR)
                return InterpretationResult(status=status, error_code=observation.error_code)
            if raw_config:
                if error := observation.error_code:
                    return InterpretationResult(status=EvidenceReadStatus.ERROR, error_code=error)
                if observation.payload.get("cli_status") == "COMMAND_ERROR":
                    return InterpretationResult(status=EvidenceReadStatus.ERROR, error_code="COMMAND_ERROR")
                if observation.payload.get("cli_status") == "EMPTY_OUTPUT" or not any(
                    ref.stream == "stdout" and ref.captured_bytes for ref in observation.raw_output_refs
                ):
                    return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE)
            elif request.operation != READ_CLI and not observation.raw_output_refs:
                return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE)
            coverage = Coverage(
                domain=f"cli:{observation.device}:{observation.observation_id}",
                completeness=(CoverageCompleteness.PARTIAL if observation.truncated
                              else CoverageCompleteness.UNKNOWN),
                negative_proof=NegativeProofStatus.OPEN_WORLD,
            )
            record = EvidenceRecord(
                evidence_id=f"ev:{observation.observation_id}:raw-cli",
                observation_id=observation.observation_id,
                case_id=observation.case_id,
                subject_key=f"cli:{observation.device}:{observation.observation_id}",
                fact={"kind": "raw_cli", "device": observation.device,
                      "command": request.args.get("command") or observation.payload.get("command"),
                      **({"source_operation": request.operation}
                         if request.operation != READ_CLI else {}),
                      **({"capture_scope": observation.payload["capture_scope"]}
                         if "capture_scope" in observation.payload else {}),
                      "raw_output_refs": [ref.model_dump(mode="json")
                                          for ref in observation.raw_output_refs]},
                coverage=coverage,
                version=VersionAnchor(
                    observed_at=observation.collected_at,
                    collection_started_at=observation.collection_started_at,
                    collection_ended_at=observation.collection_ended_at,
                    config_epoch=observation.payload.get("config_epoch"),
                    state_epoch=observation.payload.get("state_epoch"),
                    version_scope=observation_version_scope(observation),
                ),
                origin=EvidenceOrigin.OBSERVED_STATE,
                capability=READ_CLI,
                parser_version=RAW_CLI_PARSER_VERSION,
                initiator=observation.initiator, executor=observation.executor,
                task_ref=observation.task_ref,
            )
            return InterpretationResult(
                status=EvidenceReadStatus.ACQUIRED, coverage=coverage, records=(record,),
            )
        if observation.normalization_status in {"UNSUPPORTED", "FAILED"}:
            return InterpretationResult(
                status=(EvidenceReadStatus.UNSUPPORTED
                        if observation.normalization_status == "UNSUPPORTED"
                        else EvidenceReadStatus.ERROR),
                error_code=observation.normalization_error,
            )
        partial = observation.has_partial_normalization
        if observation.status is not ObservationStatus.SUCCEEDED and not partial:
            status = {
                ObservationStatus.PERMISSION_DENIED: EvidenceReadStatus.BLOCKED,
                ObservationStatus.UNSUPPORTED: EvidenceReadStatus.UNSUPPORTED,
            }.get(observation.status, EvidenceReadStatus.ERROR)
            # P2-3：不再把执行失败折叠成无细节的取证状态——原始工具错误码（超时/
            # 权限拒绝/不支持/输出截断等）必须随 `InterpretationResult` 上浮，
            # 让诊断侧能看到“为什么没拿到证据”，而不是当成“没有该对象”。
            return InterpretationResult(
                status=status,
                error_code=observation.error_code,
            )
        if observation.error_code is not None and not partial:
            raise ObservationProcessingError(observation.observation_id, "unexpected tool error")

        try:
            capability = self._capabilities.get(request.operation)
        except UnsupportedCapability as exc:
            raise ObservationProcessingError(
                observation.observation_id, "no registered capability"
            ) from exc
        if isinstance(capability, DeviceConfigCapability):
            raise ObservationProcessingError(observation.observation_id, "expected a structured read capability")
        if not observation.payload:
            return InterpretationResult(status=EvidenceReadStatus.INCOMPLETE)

        try:
            result = capability.interpret_payload(request, observation.payload)
        except (ContractViolation, ValidationError) as exc:
            # 能力契约要求显式失败；这里保留能力给出的原因，便于定位越界或
            # Schema 不匹配，而不是把解析失败静默成“没有对象”。
            raise ObservationProcessingError(observation.observation_id, str(exc)) from exc

        if observation.truncated and any(
            coverage.completeness is CoverageCompleteness.COMPLETE
            for coverage in (result.coverage, *(draft.coverage for draft in result.evidence))
            if coverage is not None
        ):
            raise ObservationProcessingError(
                observation.observation_id, "truncated output cannot have complete coverage"
            )

        if not result.evidence:
            return InterpretationResult(status=result.status, coverage=result.coverage)

        records = [
            self._bind_record(
                observation, capability, draft
            )
            for draft in result.evidence
        ]
        return InterpretationResult(
            status=result.status,
            coverage=result.coverage,
            records=tuple(records),
        )

    @staticmethod
    def _bind_record(
        observation: ObservationRecord,
        capability: ReadCapability,
        draft: CapabilityEvidenceDraft,
    ) -> EvidenceRecord:
        r"""把一条事实草稿绑定为完整的 `EvidenceRecord`（Step 2 / 2-c）。

        配置证据（携带 `source_span`）按决定 6 的公式计算稳定 `evidence_id`，
        非配置证据保持历史 ``ev:{obs}:{kind}`` 公式，确保既有证据身份不改变。
        """
        return EvidenceRecord(
            evidence_id=config_evidence_id(
                observation_id=observation.observation_id,
                evidence_kind=capability.evidence_kind,
                draft=draft,
            ),
            observation_id=observation.observation_id,
            case_id=observation.case_id,
            subject_key=draft.subject_key,
            fact=draft.fact,
            coverage=draft.coverage,
            version=VersionAnchor(
                observed_at=observation.collected_at,
                collection_started_at=observation.collection_started_at,
                collection_ended_at=observation.collection_ended_at,
                config_epoch=draft.config_epoch,
                state_epoch=draft.state_epoch,
                version_scope=observation_version_scope(observation),
            ),
            origin=draft.origin,
            # 能力指纹必须在这里绑定：`fact` 的键空间由能力定义，只有记下
            # “谁产出的”才能让消费方找回同一个能力去解释/展示它。
            capability=capability.operation,
            parser_version=capability.parser_version,
            semantic_model_version=capability.semantic_model_version,
            source_span=draft.source_span,
            source_config_digest=draft.source_config_digest,
            # 谱系归属（P2-2 / P4）：解释器不发明发起者/操作者，而是原样搬入来源观测里
            # 已经由**可信网关**绑定好的值；同一条观测派生的多条证据共享这两个身份。
            # `task_ref`（验证任务引用）是来源观测上显式标注的任务维度，同样原样搬入。
            initiator=observation.initiator,
            executor=observation.executor,
            task_ref=observation.task_ref,
        )


def config_evidence_id(
    *,
    observation_id: str,
    evidence_kind: str,
    draft: CapabilityEvidenceDraft,
) -> str:
    r"""按 Step 2 决定 6 的公式计算配置证据的稳定身份。

    \[
    \operatorname{EvidenceId} =
    H(\text{observationId},\ \text{factKind},\ \text{sourceLocator},
    \ \text{normalizedFact})
    \]

    只对携带 `source_span` 的配置证据使用本公式；非配置证据返回历史公式
    ``ev:{obs}:{kind}``（幂等性与既有身份不变）。

    Args:
        observation_id: 源观测标识。
        evidence_kind: 能力声明的证据种类后缀。
        draft: 待绑定的事实草稿。

    Returns:
        稳定且在同一观测内互不碰撞的证据标识。
    """
    if draft.source_span is None:
        return f"ev:{observation_id}:{evidence_kind}"
    locator = draft.source_span.model_dump(mode="json")
    selector = json.dumps(
        [observation_id, evidence_kind, locator, draft.fact],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(selector.encode("utf-8")).hexdigest()
    return f"ev:{observation_id}:{evidence_kind}:{digest[:16]}"
