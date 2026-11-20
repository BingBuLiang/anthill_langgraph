r"""把已提交的结构化结果渲染为可读文本（Presenter）。

入口只负责展示：本模块不调用模型、不读取设备、不修改任何记录，只按固定模板
把 `VerificationReport` 与 `VerificationFinding` 转成便于人或脚本核对的多行文本。
`CaseRunResult.rendered_answer` 就来自这里，避免 CLI 直接拼接模型字符串。
"""

from collections.abc import Mapping

from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import VerificationReport

_NOTE = (
    "note: 本次只执行了 Hypothesis Verification（L3/L4）。"
    "未提交 L5 诊断结论，因此 Case 状态按 ABSTAINED 记录。"
)


def render_verification_report(
    report: VerificationReport,
    *,
    findings: Mapping[str, VerificationFinding],
    context: Mapping[str, str] | None = None,
) -> str:
    r"""渲染一次验证报告。

    Args:
        report: 已由 Host 接收的验证报告。
        findings: `finding_ref` 到官方 Finding 记录的映射；缺失的引用按未知处理。
        context: 附加的接入上下文（实验名、设备、快照标签等），仅用于展示。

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
    lines.append(_NOTE)
    return "\n".join(lines)
