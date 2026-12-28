"""Present committed diagnostic snapshots without changing Case state."""


from pydantic import Field, JsonValue, computed_field

from anthill.case.records import CaseStatus, OutputSpec
from anthill.case.result import DiagnosisResult
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.output import scoring_line


class CaseRunResult(StrictModel):
    """已提交的 Case 状态与结果。呈现错误不改变权威诊断记录。"""

    case_id: str = Field(min_length=1)
    status: CaseStatus
    diagnosis_ref: str | None = None
    rendered_answer: str | None = None
    diagnosis_result: DiagnosisResult | None = None
    presentation_error: str | None = None
    termination: dict[str, JsonValue] | None = None
    investigation_snapshot: dict[str, JsonValue] | None = None
    diagnosis_trace: tuple[dict[str, JsonValue], ...] = ()

    @computed_field
    @property
    def diagnostic_decision(self) -> str | None:
        return self.diagnosis_result.diagnostic_decision if self.diagnosis_result else None


def render_diagnosis_result(result: DiagnosisResult, output: OutputSpec | None) -> str:
    """Project only what was committed; never infer or choose task output fields."""
    if output is not None and output.adapter_options:
        lines = (line for row in result.results if row.decision == "CONCLUDE"
                 for line in _render_saved(row, output).splitlines())
        return "\n".join(dict.fromkeys(lines))
    return "\n".join(_render_saved(row, output) for row in result.results)


def _render_saved(proposal, output):

    if proposal.decision != "CONCLUDE":
        return "\n".join((
            proposal.summary or "",
            *(f"Unresolved: {item}" for item in proposal.unresolved),
            *(f"Limitation: {item}" for item in proposal.limitations),
            *((f"Follow-up: {proposal.follow_up}",) if proposal.follow_up else ()),
        ))
    if output is not None and output.adapter_options:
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
    for hypothesis, mechanism in proposal.mechanisms.items():
        numbers = ", ".join(str(index + 1) for index in range(len(proposal.locations)))
        lines.append(f"Mechanism {hypothesis}" + (f" (locations {numbers})" if numbers else "")
                     + f": {mechanism}")
    for index, location in enumerate(proposal.locations, 1):
        place = f"{location.device} / {location.object}" if location.device else location.object
        lines.append(f"Location {index} [{location.fault_kind}]: {place}")
        lines.append(f"  References: {', '.join(location.references)}")
    cited = sorted({ref for binding in proposal.basis_bindings for ref in binding.source_refs})
    lines.extend((
        f"Evidence IDs: {', '.join(cited) or '(none)'}",
    ))
    return "\n".join(lines)


def render_diagnosis_stop(status: CaseStatus, reason: str) -> str:
    return f"{status.value}: {reason}"


def present_case(case, terminal):
    if case.diagnosis_result:
        try:
            return render_diagnosis_result(case.diagnosis_result, case.task.output_spec), None
        except (ValueError, TypeError, ContractViolation, IndexError) as error:
            return None, str(error)
    if terminal:
        if case.task.output_spec and case.task.output_spec.adapter_options:
            return "", None
        return render_diagnosis_stop(case.status, terminal["reason_code"]), None
    return None, None
