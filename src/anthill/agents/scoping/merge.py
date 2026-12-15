r"""把 Scoping Agent 的补齐结果并入确定性解释。

合并规则由 Host 拥有，Agent 无法通过输出改变规则本身：

- 症状：去重后拼接，确定性规则抽到的排在前面；
- 症状类型：规则优先，Agent 只能补 `UNCLASSIFIED`；按 `symptom_id` 应用，
  引用不存在的 ID 会被拒绝并记入 notes；
- 禁止读取 / 排除归因 / 禁止操作：取并集，Agent 无法撤销；
- “只查哪些设备”：两侧都非空时取交集；交集为空时要求澄清；
- 输出规格：确定性规则已经抽出时不覆盖；
- 报告上下文：按 (kind, statement) 去重。

合并结果仍只是候选 $(\hat g,\hat\pi_u,\hat\omega,\hat\eta)$，
是否生效要等 `ResolvePolicy` 核定。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import Field, model_validator

from anthill.entrypoints.interpretation import TaskInterpretation, TaskInterpretationDraft
from anthill.agents.scoping.symptoms import accept_symptom_type
from anthill.host.task_constraints import UserTaskConstraints
from anthill.contracts.base import StrictModel
from anthill.case.records import (
    ContextStatement, DiagnosisGoal, OutputSpec, ReportedContextItem, ReportedSymptom,
    SymptomDescription, SymptomType,
)
from anthill.case.errors import TaskInterpretationError
from anthill.agents.scoping.gaps import InterpretationGap

if TYPE_CHECKING:
    from anthill.host.structured import StructuredModel


class SymptomTypeAssignment(StrictModel):
    """Only classify existing unclassified symptoms."""

    symptom_id: str = Field(min_length=1, description="Existing symptom ID.")
    symptom_type: SymptomType = Field(description="Proposed category of the reported behavior.")


class TaskInterpretationProposal(StrictModel):
    """Clarify reported symptoms, restrictions and starting hints using the operator input. Leave unsupported details unspecified."""

    symptoms: tuple[SymptomDescription, ...] = Field((), description="Additional reported symptoms.")
    symptom_types: tuple[SymptomTypeAssignment, ...] = Field(
        (), description="Labels for existing unclassified symptoms.",
    )
    requested_constraints: UserTaskConstraints | None = Field(
        None, description="Restrictions explicitly requested by the operator.",
    )
    constraint_source_quotes: tuple[str, ...] = Field(
        (), description="Exact clauses supporting proposed restrictions.",
    )
    unresolved_constraint_quotes: tuple[str, ...] = Field(
        default=(), max_length=8,
        description=(
            "Exact clauses with observation or attribution restrictions that need clarification."
        ),
    )
    output_spec: OutputSpec | None = Field(None, description="Explicit presentation requirements.")
    reported_context: tuple[ContextStatement, ...] = Field(
        (), description="Background statements attributed to the operator.",
    )
    seed_hints: tuple[str, ...] = Field(
        default=(), max_length=32, description="Starting points mentioned in the question.",
    )
    confidence_notes: tuple[str, ...] = Field(
        (), description="Ambiguities or limits of this interpretation.",
    )

    @model_validator(mode="after")
    def unique_symptom_assignments(self) -> TaskInterpretationProposal:
        ids = [assignment.symptom_id for assignment in self.symptom_types]
        if len(set(ids)) != len(ids):
            raise ValueError("symptom_types must not repeat a symptom_id")
        return self


_INTERPRET_TASK = """# Task Interpretation

Clarify gaps in the reported task. Separate explicit read restrictions from fault
attribution exclusions. A device mentioned in the topology is context. Preserve exact
restriction clauses and flag ambiguous restrictions. Treat reports as leads pending observation."""


async def propose_task_interpretation(
    model: StructuredModel,
    draft: TaskInterpretationDraft,
    gaps: tuple[InterpretationGap, ...],
    readable_devices: frozenset[str],
    *, token_bound: int,
) -> tuple[TaskInterpretationProposal | None, int | None]:
    return await model.invoke_proposal(
        "diagnosis.scoping",
        _INTERPRET_TASK,
        {
            "question": draft.question,
            "draft": draft.model_dump(mode="json", exclude_defaults=True, exclude={"question"}),
            "gaps": [gap.value for gap in gaps],
            "readable_devices": sorted(readable_devices),
        },
        TaskInterpretationProposal,
        max_tokens=token_bound,
    )


def merge_interpretation(
    draft: TaskInterpretationDraft,
    proposal: TaskInterpretationProposal,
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
    for symptom in proposal.symptoms:
        if symptom.description in seen:
            continue
        seen.add(symptom.description)
        symptoms.append(
            ReportedSymptom(
                symptom_id=f"symptom-{len(symptoms) + 1}",
                description=symptom.description,
                object_hints=symptom.object_hints,
                # Agent 新加的症状同样受“规则优先”约束：描述里能判定的类型
                # 以规则结果为准，Agent 的标签只用来补 UNCLASSIFIED。
                symptom_type=accept_symptom_type(
                    symptom.description, symptom.symptom_type
                ),
            )
        )
    symptoms = _apply_symptom_types(symptoms, proposal, notes)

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


def _apply_symptom_types(
    symptoms: list[ReportedSymptom],
    proposal: TaskInterpretationProposal,
    notes: list[str],
) -> list[ReportedSymptom]:
    r"""按 ID 应用 Agent 的症状类型补充，并保留“规则优先”。

    三条拒绝规则都会写进 notes，而不是静默丢弃：

    - ID 不存在：Agent 引用了不存在的症状，说明它没有按 draft 回答；
    - 规则已判定：确定性分类优先，Agent 不能改写 $g$；
    - 提议 `UNCLASSIFIED` 且规则也判不出：等于没有补充。

    Args:
        symptoms: 合并后的症状列表。
        proposal: Agent 输出。
        notes: 审计说明，原地追加。

    Returns:
        应用补充后的症状列表；没有变化时返回原对象。
    """
    pending = {
        assignment.symptom_id: assignment.symptom_type
        for assignment in proposal.symptom_types
    }
    if not pending:
        return symptoms

    updated: list[ReportedSymptom] = []
    for symptom in symptoms:
        proposed = pending.pop(symptom.symptom_id, None)
        if proposed is None:
            updated.append(symptom)
            continue
        accepted = accept_symptom_type(symptom.description, proposed)
        if accepted is not proposed:
            notes.append(
                f"scoping agent symptom type for {symptom.symptom_id} ignored: "
                f"deterministic classification {accepted.value} wins"
            )
        if accepted is symptom.symptom_type:
            updated.append(symptom)
            continue
        updated.append(
            ReportedSymptom(
                symptom_id=symptom.symptom_id,
                description=symptom.description,
                object_hints=symptom.object_hints,
                symptom_type=accepted,
                source=symptom.source,
            )
        )
    for unknown in sorted(pending):
        notes.append(
            f"scoping agent symptom type for {unknown} ignored: no such symptom in the goal"
        )
    return updated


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
            narrowed = {d.upper() for d in requested} & {
                d.upper() for d in proposal.requested_devices
            }
            if not narrowed:
                raise TaskInterpretationError(
                    "CONSTRAINT_CONFLICT: disjoint investigation restrictions require clarification"
                )
            requested = frozenset(narrowed)

    denied = draft.denied_read_devices | proposal.denied_read_devices
    if {d.upper() for d in requested} & {d.upper() for d in denied}:
        raise TaskInterpretationError(
            "CONSTRAINT_CONFLICT: requested and denied devices require clarification"
        )
    return UserTaskConstraints(
        requested_devices=requested,
        denied_read_devices=denied,
        excluded_fault_targets=(
            draft.excluded_fault_targets | proposal.excluded_fault_targets
        ),
        denied_operations=draft.denied_operations | proposal.denied_operations,
    )


def _merge_context(
    draft: tuple[ReportedContextItem, ...],
    proposal: tuple[ContextStatement, ...],
) -> tuple[ReportedContextItem, ...]:
    merged = list(draft)
    seen = {(item.kind, item.statement) for item in merged}
    for item in proposal:
        key = (item.kind, item.statement)
        if key in seen:
            continue
        seen.add(key)
        merged.append(ReportedContextItem(**item.model_dump()))
    return tuple(merged)
