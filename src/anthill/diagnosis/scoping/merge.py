r"""把 Scoping Agent 的补齐结果并入确定性解释。

合并规则由 Host 拥有，Agent 无法通过输出改变规则本身：

- 症状：去重后拼接，确定性规则抽到的排在前面；
- 禁止读取 / 排除归因 / 禁止操作：取并集，Agent 无法撤销；
- “只查哪些设备”：两侧都非空时取交集；交集为空说明 Agent 与用户冲突，
  此时保留确定性结果而不放宽；
- 输出规格：确定性规则已经抽出时不覆盖；
- 报告上下文：按 (kind, statement) 去重。

合并结果仍只是候选 $(\hat g,\hat\pi_u,\hat\omega,\hat\eta)$，
是否生效要等 `ResolvePolicy` 核定。
"""

from __future__ import annotations

from anthill.case.interpretation import (
    TaskInterpretation,
    TaskInterpretationDraft,
    UserTaskConstraints,
)
from anthill.contracts.case import DiagnosisGoal, ReportedContextItem, ReportedSymptom
from anthill.diagnosis.scoping.agent import ScopingAgentProposal
from anthill.diagnosis.scoping.gaps import InterpretationGap


def merge_interpretation(
    draft: TaskInterpretationDraft,
    proposal: ScopingAgentProposal,
    *,
    gaps: tuple[InterpretationGap, ...] = (),
) -> TaskInterpretation:
    r"""把 Agent 的补齐结果并入确定性解释。

    合并规则偏向**保留用户已表达的限制**：Agent 只能补充，不能放宽。

    Args:
        draft: 确定性解释结果。
        proposal: Agent 输出。
        gaps: 本次补齐覆盖的缺口，写入 notes 供审计。

    Returns:
        完整的解释结果。

    Raises:
        TaskInterpretationError: 合并后仍然没有症状。
    """
    notes = list(draft.notes)
    symptoms = list(draft.goal.symptoms) if draft.goal is not None else []
    seen = {symptom.description for symptom in symptoms}
    if proposal.goal is not None:
        for symptom in proposal.goal.symptoms:
            if symptom.description in seen:
                continue
            seen.add(symptom.description)
            symptoms.append(
                ReportedSymptom(
                    symptom_id=f"symptom-{len(symptoms) + 1}",
                    description=symptom.description,
                    object_hints=symptom.object_hints,
                )
            )

    constraints = _merge_constraints(
        draft.requested_constraints, proposal.requested_constraints, notes
    )
    context = _merge_context(draft.reported_context, proposal.reported_context)

    if gaps:
        notes.append(
            "scoping agent resolved gaps: " + ", ".join(gap.value for gap in gaps)
        )
    notes.extend(f"scoping agent: {note}" for note in proposal.confidence_notes)

    merged = TaskInterpretationDraft(
        question=draft.question,
        goal=DiagnosisGoal(symptoms=tuple(symptoms)) if symptoms else None,
        requested_constraints=constraints,
        output_spec=draft.output_spec or proposal.output_spec,
        reported_context=context,
        notes=tuple(notes),
    )
    return merged.require_goal(gaps=gaps)


def _merge_constraints(
    draft: UserTaskConstraints,
    proposal: UserTaskConstraints | None,
    notes: list[str],
) -> UserTaskConstraints:
    if proposal is None:
        return draft

    requested = draft.requested_devices
    if proposal.requested_devices:
        if not requested:
            requested = proposal.requested_devices
        else:
            narrowed = requested & proposal.requested_devices
            if narrowed:
                requested = narrowed
            else:
                notes.append(
                    "scoping agent proposed a disjoint 'only investigate' set; "
                    "kept the user's original narrowing"
                )

    return UserTaskConstraints(
        requested_devices=requested,
        denied_read_devices=draft.denied_read_devices | proposal.denied_read_devices,
        excluded_fault_targets=(
            draft.excluded_fault_targets | proposal.excluded_fault_targets
        ),
        denied_operations=draft.denied_operations | proposal.denied_operations,
    )


def _merge_context(
    draft: tuple[ReportedContextItem, ...],
    proposal: tuple[ReportedContextItem, ...],
) -> tuple[ReportedContextItem, ...]:
    merged = list(draft)
    seen = {(item.kind, item.statement) for item in merged}
    for item in proposal:
        key = (item.kind, item.statement)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return tuple(merged)
