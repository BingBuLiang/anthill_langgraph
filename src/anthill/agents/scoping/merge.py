"""Merge additional user-reported symptoms and conservative restrictions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import Field

from anthill.agents.scoping.gaps import InterpretationGap
from anthill.case.records import DiagnosisGoal, OutputSpec, Symptom
from anthill.contracts.base import StrictModel
from anthill.entrypoints.interpretation import (
    TaskInterpretation,
    TaskInterpretationDraft,
    TaskInterpretationError,
    object_hints,
)
from anthill.host.task_constraints import UserTaskConstraints

if TYPE_CHECKING:
    from anthill.host.structured import StructuredModel


class TaskInterpretationProposal(StrictModel):
    """Clarify reported symptoms, restrictions and starting hints using the operator input. Leave unsupported details unspecified."""

    symptoms: tuple[str, ...] = Field((), description="Additional reported symptoms.")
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
    seed_hints: tuple[str, ...] = Field(
        default=(), max_length=32, description="Starting points mentioned in the question.",
    )
    confidence_notes: tuple[str, ...] = Field(
        (), description="Ambiguities or limits of this interpretation.",
    )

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
        if symptom in seen:
            continue
        seen.add(symptom)
        symptoms.append(Symptom(symptom_id=f"symptom-{len(symptoms)+1}", description=symptom, object_hints=object_hints(symptom)))
    constraints = _merge_constraints(
        draft.requested_constraints, proposal.requested_constraints, notes
    )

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
