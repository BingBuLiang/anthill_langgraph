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

import re
from collections.abc import Mapping, Sequence
from ipaddress import ip_address

from pydantic import JsonValue

from anthill.case.coordination import ContextRevisions, open_context_gaps
from anthill.case.discovery import DiscoveryPass
from anthill.case.intent import derive_network_intents
from anthill.contracts.case import OutputSpec, TaskContract
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeedStatus
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import CaseStatus
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import VerificationReport
from anthill.contracts.relations import RELATION_SPECS
from anthill.contracts.scopes import InvestigationScope
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.context import NetworkContextView
from anthill.network.derivation import DerivationGap

_INIT_NOTE = (
    "note: 本次只完成任务解释、策略核定与初始范围初始化。"
    "General Diagnosis（L4）尚未装配，因此没有提交任何候选假设或诊断结论。"
)

_REPORT_NOTE = (
    "note: 本次只执行了 Hypothesis Verification（L3/L4）。"
    "未提交 L5 诊断结论，因此 Case 状态按 ABSTAINED 记录。"
)


def render_task_initialization(
    *,
    task: TaskContract,
    scope: InvestigationScope,
    context: Mapping[str, str] | None = None,
    notes: Sequence[str] = (),
    case_context: CaseContext | None = None,
    network_context: NetworkContextView | None = None,
    network_gaps: Sequence[DerivationGap] = (),
    discovery: DiscoveryPass | None = None,
    capabilities: CapabilityRegistry | None = None,
) -> str:
    r"""渲染任务初始化结果：$g,\pi,\omega,\eta$ 与 $\rho_0$。

    同时展示三类状态的修订号（范围 / 网络视图 / Case Context）与当前上下文缺口。
    三者刻意独立：回答一条需求不会前进范围版本，登记一条关系也不会。展示层因此
    只并列显示真实修订号，不合成“统一版本”，也不缓存它们。

    Args:
        task: 已冻结的核心契约。
        scope: 初始调查范围。
        context: 接入上下文（实验名、可读设备、快照标签），仅用于展示。
        notes: 任务解释阶段的说明，供人工复核。
        case_context: Case 级需求记录；给出时展示需求状态，否则只展示范围里的
            初始提议快照。两者不会同时出现，避免同一需求被显示两遍。
        network_context: 局部网络关系视图 $\widehat T_0$；给出时展示已知关系。
            展示的每条关系都带来源，且明确标注“不是已验证拓扑”。
        network_gaps: 没有派生出关系的输入及其原因；与关系一起展示，
            避免“视图里没有”被读成“网络里没有”。
        discovery: 一轮受控发现的结果；给出时展示每次读取的观测引用与被跳过的原因。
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

    lines.extend(_intent_lines(task))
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
    revisions = ContextRevisions.of(
        scope=scope, network_view=network_context, case_context=case_context
    )
    lines.append(f"revisions: {revisions.label()}")
    lines.extend(_candidate_domain_lines(scope))
    lines.extend(_context_need_lines(scope, case_context))
    if case_context is not None:
        gaps = open_context_gaps(case_context)
        blocked = sum(
            1 for need in gaps if need.status is ContextNeedStatus.BLOCKED
        )
        lines.append(
            "  context-gaps: (none)"
            if not gaps
            else f"  context-gaps: {len(gaps)} open (blocked: {blocked})"
        )
    if network_context is not None:
        lines.extend(_network_context_lines(network_context, network_gaps))
    if discovery is not None:
        lines.extend(_discovery_lines(discovery))

    if context:
        lines.append("context: " + ", ".join(f"{key}={value}" for key, value in context.items()))
    for note in notes:
        lines.append(f"note: {note}")
    lines.append(_INIT_NOTE)
    return "\n".join(lines)


def render_verification_report(
    report: VerificationReport,
    *,
    findings: Mapping[str, VerificationFinding],
    context: Mapping[str, str] | None = None,
    output_spec: OutputSpec | None = None,
) -> str:
    r"""渲染一次验证报告。

    Args:
        report: 已由 Host 接收的验证报告。
        findings: `finding_ref` 到官方 Finding 记录的映射；缺失的引用按未知处理。
        context: 附加的接入上下文（实验名、设备、快照标签等），仅用于展示。
        output_spec: 用户要求的输出规格；只影响展示，不改变内部结论粒度。

    Returns:
        多行纯文本摘要；内容只包含报告与 Finding 中已有的字段。
    """
    lines = [
        f"verification report: {report.case_id} / {report.goal_id}",
        f"assignment: {report.assignment_ref}",
        f"status: {report.status.value} | stop: {report.stop_reason} | rounds: {report.rounds}",
        f"decision impact: {report.decision_impact}",
    ]
    if context:
        lines.append("context: " + ", ".join(f"{key}={value}" for key, value in context.items()))
    if report.read_statuses:
        lines.append("read statuses: " + ", ".join(report.read_statuses))

    if report.evidence_reason_codes:
        lines.append("evidence selection: " + ", ".join(report.evidence_reason_codes))

    if report.obligations:
        lines.append("verification obligations:")
        lines.extend(
            f"- {item.obligation_id}: {item.role} {item.status.value} ({item.reason_code})"
            + (f" / finding={item.finding_ref}" if item.finding_ref else "")
            for item in report.obligations
        )

    lines.append("findings:")
    if not report.finding_refs:
        lines.append("- (none)")
    for ref in report.finding_refs:
        finding = findings.get(ref)
        if finding is None:
            lines.append(f"- {ref}: UNRESOLVED (not committed)")
            continue
        lines.append(
            f"- {finding.finding_id}: claim={finding.claim_id} "
            f"predicate={finding.predicate_truth.value} assertion={finding.assertion_truth.value}"
        )
        if finding.evidence_refs:
            lines.append("  evidence: " + ", ".join(finding.evidence_refs))
        for gap in (*finding.missing_requirements, *finding.missing_facts):
            lines.append(f"  missing: {gap}")
        if finding.unresolved_reason is not None:
            lines.append(f"  reason: {finding.unresolved_reason}")

    if report.unresolved_conditions:
        lines.append("gaps:")
        lines.extend(f"- {condition}" for condition in report.unresolved_conditions)
    if report.contradiction_refs:
        lines.append("contradictions: " + ", ".join(report.contradiction_refs))

    if output_spec is not None:
        lines.append("answer format: " + _output_spec_line(output_spec))
        lines.append(
            "answer format note: 未按该格式渲染最终答案：当前没有 Host 接受的 "
            "DiagnosisResult（L5 未装配），不臆造 fault-node / fault-reason 取值。"
        )
    lines.append(_REPORT_NOTE)
    return "\n".join(lines)


def _network_context_lines(
    view: NetworkContextView, gaps: Sequence[DerivationGap]
) -> list[str]:
    r"""渲染局部网络关系视图 $\widehat T_t$。

    每条关系都带来源与类型：`REPORTED_CONNECTIVITY` 只是“用户说这两台设备之间有
    连接”，不是物理直连；`PHYSICAL_LINK` 才带接口端点。没有版本锚点的记录直接
    显示 "epoch=none"，表示“版本未知”，而不是“与所有版本兼容”。缺口单独列出，
    因为这里**没有**负向覆盖：

    \[
    (u,v)\notin\widehat T_t\;\not\Rightarrow\;(u,v)\notin T .
    \]
    """
    lines = [
        f"network-context (local relations rev {view.revision}, "
        f"{len(view.groups())} semantic groups; reported or observed, not verified topology):"
    ]
    if not view.relations:
        lines.append("  relations: (none)")
    for relation in view.relations:
        anchor = relation.version_anchor
        epoch = "none" if anchor is None else f"{anchor.config_epoch}/{anchor.state_epoch}"
        arrow = "→" if relation.directed else "—"
        lines.append(
            f"  - {relation.relation_type.value} [{relation.origin.value}] "
            f"{_ref_line(relation.source_object)} {arrow} {_ref_line(relation.target_object)}"
        )
        lines.append(
            f"    refs: {', '.join(relation.source_refs)} | epoch: {epoch}"
        )
    if not gaps:
        lines.append("  gaps: (none)")
        return lines
    lines.append("  gaps (no relation derived; not evidence of absence):")
    for gap in gaps:
        lines.append(f"  - {gap.source_ref}: {gap.reason.value} ({gap.detail})")
    return lines


def _ref_line(ref: ObjectRef) -> str:
    r"""把一个对象引用渲染成 `TYPE(key=value, ...)`；缺失的身份键不补。"""
    identity = ", ".join(f"{key}={value}" for key, value in sorted(ref.identity.items()))
    return f"{ref.object_type.value}({identity})"


def _candidate_domain_lines(scope: InvestigationScope) -> list[str]:
    r"""渲染候选机制领域 $\Phi$：带理由与关联症状，明确标注“未验证”。"""
    if not scope.candidate_domains:
        return ["  candidate-domains: (none)"]
    lines = ["  candidate-domains (unverified investigation directions):"]
    for proposal in scope.candidate_domains:
        symptoms = ",".join(str(index) for index in proposal.related_symptom_indices)
        lines.append(
            f"  - {proposal.domain.value} (symptoms: {symptoms}): {proposal.rationale}"
        )
    return lines


def _context_need_lines(
    scope: InvestigationScope, case_context: CaseContext | None
) -> list[str]:
    r"""渲染上下文需求 $N$。

    有 `CaseContext` 时展示权威记录（身份 + 状态 + 版本）；否则只展示范围里的
    初始提议快照，并明确标注“尚未纳入跟踪”——提议不是状态记录。
    """
    if case_context is not None:
        if not case_context.needs:
            return [f"  context-needs (case context rev {case_context.revision}): (none)"]
        lines = [
            f"  context-needs (case context rev {case_context.revision}, "
            f"{len(case_context.open_needs)} open):"
        ]
        for need in case_context.needs:
            symptoms = ",".join(str(index) for index in need.related_symptom_indices)
            suffix = f" (symptoms: {symptoms})" if symptoms else ""
            lines.append(
                f"  - {need.need_id} [{need.status.value}] "
                f"{need.kind.value}{suffix}: {need.question}"
            )
            lines.append(f"    purpose: {need.purpose}")
            if need.related_object_hints:
                lines.append("    objects: " + ", ".join(need.related_object_hints))
            if need.source_refs:
                lines.append("    source: " + ", ".join(need.source_refs))
            if need.resolution_refs:
                lines.append("    resolved-by: " + ", ".join(need.resolution_refs))
            if need.blocked_reason:
                code = f"[{need.block_code.value}] " if need.block_code is not None else ""
                lines.append(f"    blocked: {code}{need.blocked_reason}")
            if need.superseded_by:
                lines.append(f"    superseded-by: {need.superseded_by}")
        return lines

    if not scope.context_need_seeds:
        return ["  context-needs: (none)"]
    lines = ["  context-need-seeds (initial proposals, not yet tracked):"]
    for need in scope.context_need_seeds:
        symptoms = ",".join(str(index) for index in need.related_symptom_indices)
        lines.append(f"  - {need.kind.value} (symptoms: {symptoms}): {need.question}")
        lines.append(f"    purpose: {need.purpose}")
        if need.related_object_hints:
            lines.append("    objects: " + ", ".join(need.related_object_hints))
    return lines


def _intent_lines(task: TaskContract) -> list[str]:
    r"""渲染网络意图 $\widehat I_t$（$\eta$ 的分层投影）。

    每条意图都标明层级与来源：用户报告恒为 `INFERRED`，绝不会显示成
    `EXPLICIT`；来源与依据引用保留，读者能一路追回 $\eta$ 的原始陈述。
    """
    intents = derive_network_intents(task)
    if not intents:
        return ["network-intents (projected from reported context): (none)"]
    lines = ["network-intents (reported or inferred, not authoritative design intent):"]
    for item in intents:
        scope = ", ".join(
            f"{ref.object_type.value}({', '.join(ref.identity.values())})"
            for ref in item.scope_refs
        )
        basis = ", ".join(item.basis_refs)
        lines.append(
            f"  - {item.intent_id} [{item.level.value}] [{item.origin.value}] "
            f"{item.category.value}: {item.statement}"
        )
        if scope:
            lines.append(f"    scope: {scope}")
        if basis:
            lines.append(f"    basis: {basis}")
        if item.version is not None:
            lines.append(f"    version: {item.version}")
    return lines


def _capability_transparency_lines(
    task: TaskContract,
    capabilities: CapabilityRegistry | None,
    network_context: NetworkContextView | None,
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
        "  model-expressible relation-types: "
        + _join(rel.value for rel in sorted(RELATION_SPECS, key=lambda rel: rel.value))
    )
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
            {record.relation_type.value for record in network_context.relations}
        )
        lines.append(
            "  observed relation-types: " + ("(none yet)" if not observed else _join(observed))
        )
    lines.append(
        "  note: model-expressible ≠ adapter-readable ≠ policy-allowed ≠ case-observed; "
        "empty observed lists mean not yet observed, not absent from the network"
    )
    return lines


def _discovery_lines(passed: DiscoveryPass) -> list[str]:
    r"""渲染一轮受控发现及其真正提交的上下文增量。

    四件事分开显示，避免把“读到了”读成“回答了”：

    \[
    \text{observation}\ \neq\ \text{evidence}\ \neq\ \text{relation}\ \neq\ \text{resolved need}.
    \]

    失败观测（超时、权限拒绝、回显不可识别）同样列出并标注错误码，因为它们是
    “这次没读到”，不是“网络里没有”。关系派生缺口也单独列出：缺口不是
    “这条关系不存在”的证明。
    """
    evidence_count = sum(len(increment.evidence_refs) for increment in passed.increments)
    added_relations = sum(
        len(increment.added_relation_refs) for increment in passed.increments
    )
    lines = [
        "context-discovery (read-only pass; "
        f"{passed.reads} read(s), {evidence_count} evidence record(s), "
        f"{added_relations} relation(s) added, "
        f"{len(passed.resolutions)} need(s) resolved):"
    ]
    increments = {increment.need_id: increment for increment in passed.increments}
    for execution in passed.executions:
        request = execution.admission.request
        observation = execution.observation
        if request is None or observation is None:  # 由 DiscoveryExecution 不变量保证
            continue
        lines.append(
            f"  - {execution.need_id} [ADMITTED] {request.operation} @ {request.device} "
            f"({request.scope.vrf}/{request.scope.afi_safi}) -> "
            f"{observation.observation_id} {observation.status.value}"
        )
        if observation.error_code:
            lines.append(f"    error: {observation.error_code}")
        lines.append(
            "    charge: "
            + ", ".join(
                f"{resource.value}={amount}"
                for resource, amount in sorted(
                    execution.committed.items(), key=lambda item: item[0].value
                )
            )
        )
        increment = increments.get(execution.need_id)
        if increment is None:  # 由 DiscoveryPass 不变量保证
            continue
        if increment.processing_error is not None:
            lines.append(f"    interpretation: ERROR ({increment.processing_error})")
        if increment.evidence_refs:
            lines.append(
                f"    evidence: {increment.evidence_status.value} "
                + ", ".join(increment.evidence_refs)
            )
        else:
            lines.append(f"    evidence: {increment.evidence_status.value} (none)")
        if increment.relation_refs:
            lines.append(
                f"    relations: {len(increment.added_relation_refs)} added / "
                f"{len(increment.relation_refs)} derived ("
                + ", ".join(increment.relation_refs)
                + ")"
            )
        else:
            lines.append("    relations: (none)")
        for gap in increment.derivation_gaps:
            lines.append(f"    relation-gap: {gap.reason.value} ({gap.detail})")
        if increment.assessment is not None:
            lines.append(
                "    assessment: "
                f"{increment.assessment.coverage.value} "
                f"({increment.assessment.reason.value})"
            )
            if increment.assessment.supporting_refs:
                lines.append(
                    "      supporting: "
                    + ", ".join(increment.assessment.supporting_refs)
                )
    for skip in passed.skips:
        reason = (
            skip.admission_status.value
            if skip.admission_status is not None
            else skip.plan_status.value
        )
        lines.append(f"  - {skip.need_id} [{reason}] {skip.detail}")
    if passed.deferred:
        lines.append(
            "  deferred (pass read budget spent, not blocked): " + ", ".join(passed.deferred)
        )
    if passed.resolutions:
        lines.append("  resolved:")
        for resolution in passed.resolutions:
            source = resolution.cause.value
            if resolution.observation_id is not None:
                source += f" via {resolution.observation_id}"
            lines.append(
                f"  - {resolution.need_id} [{source}] refs: "
                + ", ".join(resolution.resolution_refs)
            )
    progress = passed.progress
    lines.append(
        f"  progress: {len(progress.new_evidence_refs)} new evidence fact(s), "
        f"{len(progress.new_relation_refs)} new relation(s), "
        f"{len(progress.changed_need_ids)} need change(s), "
        f"scope changed={str(progress.scope_changed).lower()}"
    )
    if not (passed.executions or passed.skips or passed.deferred or passed.resolutions):
        lines.append("  (no open context need)")
    lines.append(
        "  note: 观测、证据、关系与需求回答是四次独立提交；读取成功不等于需求已回答，"
        "读取失败也不等于对象不存在。"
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


def _requested_destination(task: TaskContract | None) -> str | None:
    """Use an explicitly assigned destination only when the task is unambiguous."""
    if task is None:
        return None
    assignments = re.findall(
        r"\b(?:use|and)\s+([0-9a-fA-F:.]+)\s+for\s+destination-IP\b",
        task.question,
        flags=re.IGNORECASE,
    )
    addresses = set()
    for value in assignments:
        try:
            addresses.add(str(ip_address(value)))
        except ValueError:
            return None
    return next(iter(addresses)) if len(addresses) == 1 else None


def render_diagnosis_result(
    result: DiagnosisResult, output: OutputSpec | None, task: TaskContract | None = None,
) -> str:
    """Project committed fields and explicit task assignments without changing the result."""
    anchors = result.proposal.anchors
    requested_destination = _requested_destination(task)
    if output is not None and output.format == "LINE_RECORDS" and output.delimiter:
        lines: list[str] = []
        for anchor in anchors:
            reason = result.fault_reasons.get(anchor.hypothesis_ref)
            values = {
                "fault-node": anchor.device,
                "destination-IP": anchor.destination or requested_destination,
                "fault-port": anchor.fault_port,
                "fault-reason": reason,
            }
            if output.allowed_fault_reasons and reason not in output.allowed_fault_reasons:
                values["fault-reason"] = None
            for fields in (output.fields, *output.alternate_field_sets):
                record = tuple(values.get(field) for field in fields)
                if all(value and output.delimiter not in value and "\n" not in value
                       and "\r" not in value for value in record):
                    lines.append(output.delimiter.join(value for value in record if value))
                    break
        if len(lines) == len(anchors) and (output.one_fault_per_line or len(lines) == 1):
            return "\n".join(lines)
        else:
            conclusion = ""
    else:
        conclusion = ""

    if not conclusion:
        conclusion = "\n".join(
            f"{anchor.device} / {result.localization[anchor.hypothesis_ref]} — "
            f"{result.mechanisms[anchor.hypothesis_ref]}. {anchor.contribution}"
            for anchor in anchors
        )
    details = [
        f"Anchor {anchor.hypothesis_ref}: {anchor.device} / {anchor.localization} "
        f"(Evidence ID: {anchor.evidence_ref})"
        for anchor in anchors
    ]
    details.extend((
        f"Evidence IDs: {', '.join(result.evidence_ids) or '(none)'}",
        f"Config Epoch: {result.config_epoch or '(none)'}",
    ))
    return "\n".join((conclusion, *details))

def render_diagnosis_stop(
    status: CaseStatus, reason: str, partial: Mapping[str, JsonValue],
) -> str:
    lines = [f"{status.value}: {reason}"]
    if status is not CaseStatus.ABSTAINED:
        return lines[0]
    stop_code = partial.get("decision_stop_code")
    if isinstance(stop_code, str):
        lines[0] = f"ABSTAINED [{stop_code}]"
    candidates = partial.get("candidate_localizations")
    if isinstance(candidates, dict):
        lines.extend(f"Candidate {ref}: {label}" for ref, label in candidates.items())
    blockers = partial.get("blocking_unknown_refs")
    if isinstance(blockers, list) and blockers:
        lines.append(f"Blocking conditions: {', '.join(str(ref) for ref in blockers)}")
    follow_up = partial.get("follow_up")
    if isinstance(stop_code, str) and isinstance(follow_up, str):
        lines.append(f"Follow-up: {follow_up}")
    return "\n".join(lines)
