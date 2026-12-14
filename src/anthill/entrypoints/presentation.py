r"""把已提交的结构化结果渲染为可读文本（Presenter）。

入口只负责展示：本模块不调用模型、不读取设备、不修改任何记录。

两类渲染：

- `render_task_initialization`：$K^{\mathrm{core}}$、$\rho_0$ 与 $\widehat T_0$
  的摘要，用于“只完成初始化、还没跑诊断”的结果；
- `render_verification_report`：一次 L3/L4 验证报告的摘要。

两者都不产生诊断结论。$\omega$ 只在这里生效：内部记录保持完整语义，
展示层按用户要求的格式投影；若当前没有可投影的 `DiagnosisResult`，
就如实说明，而不是编造一行看起来合规的答案。

网络关系视图与报告上下文分开渲染：每条关系都带来源与版本，
并明确说明“视图里没有某条关系”不等于“网络中不存在”。
"""

from collections.abc import Mapping, Sequence

from anthill.ctbench.output import scoring_line
from anthill.case.records import CaseStatus, OutputSpec, TaskContract
from anthill.case.diagnosis import DiagnosisResult
from anthill.host.scopes import InvestigationScope
from anthill.network.capabilities import CapabilityRegistry
from anthill.topology.pool import TopologyPool

_INIT_NOTE = (
    "note: 本次只完成任务解释、策略核定与初始范围初始化。"
    "General Diagnosis（L4）尚未装配，因此没有提交任何候选假设或诊断结论。"
)


def render_task_initialization(
    *,
    task: TaskContract,
    scope: InvestigationScope,
    context: Mapping[str, str] | None = None,
    notes: Sequence[str] = (),
    network_context: TopologyPool | None = None,
    capabilities: CapabilityRegistry | None = None,
) -> str:
    r"""渲染任务初始化结果：$g,\pi,\omega,\eta$ 与 $\rho_0$。

    Args:
        task: 已冻结的核心契约。
        scope: 初始调查范围。
        context: 接入上下文（实验名、可读设备、快照标签），仅用于展示。
        notes: 任务解释阶段的说明，供人工复核。
        network_context: 局部网络关系视图 $\widehat T_0$；给出时展示已知关系。
        capabilities: 能力注册表；给出时展示能力透明投影（模型可表达 / 适配器
            可读 / 策略允许 / 案例已观察到），缺省时不展示该投影。

    Returns:
        多行纯文本摘要；不包含任何被解释成事实的报告内容。
    """
    lines = [
        f"task contract: {scope.case_id} / revision {task.revision}",
        f"goal: {task.goal.objective} @ {task.goal.target_granularity}",
        "symptoms:",
    ]
    for symptom in task.goal.symptoms:
        lines.append(
            f"- {symptom.symptom_id} [{symptom.symptom_type.value}]: {symptom.description}"
        )
        if symptom.object_hints:
            lines.append("  hints: " + ", ".join(symptom.object_hints))

    lines.extend(
        [
            "policy:",
            "  readable: " + _join(task.readable_devices),
            "  denied-read: " + _join(task.denied_read_devices),
            "  excluded-fault-targets: " + _join(task.excluded_fault_targets),
            "  allowed-operations: " + _join(task.allowed_operations),
            "  denied-operations: " + _join(task.denied_operations),
        ]
    )
    lines.append("output spec: " + _output_spec_line(task.output_spec))

    if task.reported_context:
        lines.append("reported context (unverified, user-reported):")
        lines.extend(
            f"- {item.kind.value}: {item.statement}" for item in task.reported_context
        )
    else:
        lines.append("reported context: (none)")

    lines.extend(_capability_transparency_lines(task, capabilities, network_context))

    lines.extend(
        [
            f"scope: {scope.scope_id} / rev {scope.revision} / contract-rev "
            f"{scope.task_contract_revision}",
            f"  readiness: {scope.readiness.value}",
        ]
    )
    if scope.readiness_detail:
        lines.append(f"  readiness-detail: {scope.readiness_detail}")
    lines.extend(
        [
            "  observation: " + _join(scope.observation_targets),
            "  fault-search: " + _join(scope.fault_search_targets),
            "  protocol-domains: " + _join(scope.protocol_domains),
            "  frontier: " + _join(scope.frontier_targets),
            f"  rationale: {scope.rationale}",
        ]
    )
    if context:
        lines.append("context: " + ", ".join(f"{key}={value}" for key, value in context.items()))
    for note in notes:
        lines.append(f"note: {note}")
    lines.append(_INIT_NOTE)
    return "\n".join(lines)


def _capability_transparency_lines(
    task: TaskContract,
    capabilities: CapabilityRegistry | None,
    network_context: TopologyPool | None,
) -> list[str]:
    r"""渲染能力透明投影：模型可表达 / 适配器可读 / 策略允许 / 案例已观察到。

    四个维度刻意分开：模型能表达 VRRP 关系 ≠ 适配器能采集 VRRP；适配器可读 ≠
    策略允许；策略允许 ≠ 本 Case 已观察到。缺省给出部分数据时只展示可确证的维度，
    并在结尾明示“未观察到 ≠ 不存在”。未注册或被拒绝的操作在读取授权层以
    `UnsupportedCapability` / `PermissionDenied` 显式拒绝，不会变成这里的“空”。
    """
    registered = set() if capabilities is None else set(capabilities.operations)
    allowed = (task.allowed_operations & registered) - task.denied_operations
    if not registered and not network_context:
        return ["capability transparency: (capabilities not provided)"]
    lines = ["capability transparency:"]
    lines.append(
        "  adapter-can-read operations: "
        + ("(none)" if not registered else _join(sorted(registered)))
    )
    if registered:
        lines.append(
            "  policy-allowed operations: "
            + ("(none)" if not allowed else _join(sorted(allowed)))
        )
    if network_context is not None:
        observed = sorted(
            {record.relation for record in network_context.edges.values() if not record.retracted}
        )
        lines.append(
            "  observed relation-types: " + ("(none yet)" if not observed else _join(observed))
        )
    lines.append(
        "  note: adapter-readable ≠ policy-allowed ≠ case-observed; "
        "empty observed lists mean not yet observed, not absent from the network"
    )
    return lines


def _output_spec_line(spec: OutputSpec | None) -> str:
    if spec is None:
        return "(none; use the default diagnosis report format)"
    parts = [
        f"format={spec.format}",
        f"fields={spec.delimiter.join(spec.fields) if spec.delimiter else ','.join(spec.fields)}",
    ]
    if spec.alternate_field_sets:
        parts.append(
            "alternate="
            + " | ".join(
                spec.delimiter.join(field_set) if spec.delimiter else ",".join(field_set)
                for field_set in spec.alternate_field_sets
            )
        )
    if spec.allowed_fault_reasons:
        parts.append("reasons=" + ",".join(spec.allowed_fault_reasons))
    if spec.one_fault_per_line:
        parts.append("one_fault_per_line")
    if spec.formatting_constraints:
        parts.append("constraints=" + ",".join(spec.formatting_constraints))
    return " ".join(parts)


def _join(values: frozenset[str] | Sequence[str]) -> str:
    ordered = sorted(values)
    return ", ".join(ordered) if ordered else "(none)"


def render_diagnosis_result(result: DiagnosisResult, output: OutputSpec | None) -> str:
    """Project only what was committed; never infer or choose task output fields."""
    proposal = result.proposal
    if result.diagnostic_decision != "complete":
        return "\n".join((
            proposal.summary or "",
            *(f"Unresolved: {item}" for item in proposal.unresolved),
            *(f"Limitation: {item}" for item in proposal.limitations),
            *((f"Follow-up: {proposal.follow_up}",) if proposal.follow_up else ()),
        ))
    if output is not None and output.fault_reasons_by_locator:
        if not proposal.output_selections:
            raise ValueError("The committed Result has no CTBench output selections.")
        return "\n".join(
            scoring_line(proposal.locations[selection.location_index], selection, output,
                         f"output_selections[{index}]")
            for index, selection in enumerate(proposal.output_selections)
        )
    if output is not None and output.format == "LINE_RECORDS" and output.delimiter:
        lines: list[str] = []
        for selection in proposal.output_selections:
            location = proposal.locations[selection.location_index]
            reason = selection.fault_reason
            if output.allowed_fault_reasons and reason not in output.allowed_fault_reasons:
                break
            values = {
                "fault-node": location.device, "destination-IP": selection.destination,
                "fault-port": selection.fault_port, "fault-reason": reason,
            }
            for fields in (output.fields, *output.alternate_field_sets):
                record = tuple(values.get(field) for field in fields)
                if all(value and output.delimiter not in value and "\n" not in value
                       and "\r" not in value for value in record):
                    lines.append(output.delimiter.join(value for value in record if value))
                    break
            else:
                break
        if lines and len(lines) == len(proposal.output_selections) and (
            output.one_fault_per_line or len(lines) == 1
        ):
            return "\n".join(lines)

    lines = [proposal.summary] if proposal.summary else []
    for hypothesis, mechanism in result.mechanisms.items():
        numbers = ", ".join(str(index + 1) for index in proposal.locations_by_target.get(hypothesis, ()))
        lines.append(f"Mechanism {hypothesis}" + (f" (locations {numbers})" if numbers else "")
                     + f": {mechanism}")
    for index, location in enumerate(proposal.locations, 1):
        place = f"{location.device} / {location.object}" if location.device else location.object
        lines.append(f"Location {index} [{location.fault_kind}]: {place}")
        lines.append(f"  References: {', '.join(location.references)}")
    lines.extend((
        f"Evidence IDs: {', '.join(result.evidence_ids) or '(none)'}",
        f"Config Epoch: {result.config_epoch or '(none)'}",
    ))
    return "\n".join(lines)


def render_diagnosis_stop(status: CaseStatus, reason: str) -> str:
    return f"{status.value}: {reason}"
