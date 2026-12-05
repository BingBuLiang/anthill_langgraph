"""Bind model-local cognition refs before admitting a Case turn."""

from collections.abc import Callable, Mapping
from re import fullmatch
from uuid import NAMESPACE_URL, uuid5

from anthill.case.references import ReferenceIssue
from anthill.contracts.diagnosis import CandidateInterpretation
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DiagnosisProposal,
    RecordReasoningAction,
    SubmitReasoningUpdate,
)


def _allocate_ref(case_id: str, tool_call: tuple[str, str], kind: str, alias: str) -> str:
    identity = uuid5(NAMESPACE_URL, repr((case_id, *tool_call, kind, alias)))
    return f"{kind}:{identity.hex}"


def bind_reasoning_update(
    delta: SubmitReasoningUpdate,
    *,
    case_id: str,
    tool_call: tuple[str, str],
    known: Mapping[str, set[str]],
    observation_basis: Callable[[str, str], str],
) -> tuple[DiagnosisProposal, dict[str, str]]:
    collections = {
        "interp": ("interpretations", delta.interpretations),
        "hyp": ("hypotheses", delta.hypotheses),
        "question": ("questions", delta.questions),
    }
    local_refs: dict[str, str] = {}
    types = {ref: kind for kind, refs in known.items() for ref in refs}
    for kind, (field, rows) in collections.items():
        for index, row in enumerate(rows):
            path = f"{field}[{index}].ref"
            if row.ref.startswith("local:"):
                if not fullmatch(r"local:[A-Za-z0-9_][A-Za-z0-9_.-]{0,57}", row.ref):
                    raise ReferenceIssue("REASONING_REF", "WRONG_TYPE", path, row.ref)
                ref = _allocate_ref(case_id, tool_call, kind, row.ref)
                if ref in types:
                    raise ReferenceIssue("REASONING_REF", "WRONG_TYPE", path, row.ref)
                local_refs[row.ref] = ref
                types[ref] = kind
            elif types.get(row.ref) != kind:
                problem = "WRONG_TYPE" if row.ref in types else "NOT_FOUND"
                raise ReferenceIssue("REASONING_REF", problem, path, row.ref)

    def bind(ref: str, kind: str, field: str) -> str:
        resolved = local_refs.get(ref, ref)
        if types.get(resolved) != kind:
            problem = "WRONG_TYPE" if resolved in types else "NOT_FOUND"
            raise ReferenceIssue("REASONING_REF", problem, field, ref)
        return resolved

    def basis(ref: str, field: str) -> str:
        if ref.startswith("local:") or ref in types:
            return bind(ref, "interp", field)
        return ref

    interpretations = []
    for index, row in enumerate(delta.interpretations):
        path = f"interpretations[{index}]"
        sources = {"evidence": [], "span": [], "interp": []}
        for ref in row.basis_refs:
            field = f"{path}.basis_refs"
            ref = basis(ref, field)
            if types.get(ref) == "interp":
                sources["interp"].append(ref)
            else:
                ref = observation_basis(ref, field)
                sources["span" if ref.startswith("span:") else "evidence"].append(ref)
        interpretations.append(
            CandidateInterpretation(
                ref=bind(row.ref, "interp", f"{path}.ref"),
                kind="COMBINATION_INFERENCE" if sources["interp"] else "DIRECT_READING",
                claim_text=row.statement,
                evidence_refs=tuple(dict.fromkeys(sources["evidence"])),
                span_refs=tuple(dict.fromkeys(sources["span"])),
                depends_on_interpretations=tuple(dict.fromkeys(sources["interp"])),
                hypothesis_refs=tuple(
                    bind(ref, "hyp", f"{path}.hypothesis_refs") for ref in row.hypothesis_refs
                ),
                relation_to_hypothesis=row.relation_to_hypothesis,
                target_objects=row.target_objects,
                knowledge_refs=row.knowledge_refs,
                unresolved_preconditions=row.unresolved_preconditions,
                supersedes_ref=(
                    bind(row.supersedes_ref, "interp", f"{path}.supersedes_ref")
                    if row.supersedes_ref is not None
                    else None
                ),
            )
        )

    hypotheses = []
    for index, row in enumerate(delta.hypotheses):
        path = f"hypotheses[{index}]"
        edits = {"ref": bind(row.ref, "hyp", f"{path}.ref")}
        if "rivals" in row.model_fields_set:
            edits["rivals"] = tuple(local_refs.get(ref, ref) for ref in row.rivals)
        if "necessary_question_refs" in row.model_fields_set:
            edits["necessary_question_refs"] = tuple(
                bind(ref, "question", f"{path}.necessary_question_refs")
                for ref in row.necessary_question_refs
            )
        if "basis_refs" in row.model_fields_set:
            edits["basis_refs"] = tuple(basis(ref, f"{path}.basis_refs") for ref in row.basis_refs)
        for field in row.model_fields_set & {"supports", "conflicts"}:
            edits[field] = tuple(
                item.model_copy(
                    update={
                        "basis_ids": tuple(
                            basis(ref, f"{path}.{field}[{offset}].basis_ids")
                            for ref in item.basis_ids
                        ),
                    }
                )
                for offset, item in enumerate(getattr(row, field))
            )
        hypotheses.append(row.model_copy(update=edits))

    questions = tuple(
        row.model_copy(
            update={
                "ref": bind(row.ref, "question", f"questions[{index}].ref"),
                "hypothesis_refs": tuple(
                    bind(ref, "hyp", f"questions[{index}].hypothesis_refs")
                    for ref in row.hypothesis_refs
                ),
                "supersedes_ref": (
                    bind(row.supersedes_ref, "question", f"questions[{index}].supersedes_ref")
                    if row.supersedes_ref is not None
                    else None
                ),
            }
        )
        for index, row in enumerate(delta.questions)
    )
    question_updates = []
    for index, row in enumerate(delta.question_updates):
        path = f"question_updates[{index}]"
        grounds = []
        for ref in row.basis_refs:
            if isinstance(ref, str) and ref.startswith("local:"):
                resolved = local_refs.get(ref)
                if row.outcome == "ANSWERED" or types.get(resolved) not in {"hyp", "interp"}:
                    problem = "NOT_FOUND" if resolved is None else "WRONG_TYPE"
                    raise ReferenceIssue("REASONING_REF", problem, f"{path}.basis_refs", ref)
                ref = resolved
            grounds.append(ref)
        question_updates.append(
            row.model_copy(
                update={
                    "question_ref": (
                        bind(row.question_ref, "question", f"{path}.question_ref")
                        if row.question_ref is not None
                        else None
                    ),
                    "basis_refs": tuple(grounds),
                }
            )
        )
    return DiagnosisProposal(
        action=RecordReasoningAction(),
        hypotheses=tuple(hypotheses),
        candidate_interpretations=tuple(interpretations),
        critical_unknowns=questions,
        question_dispositions=tuple(question_updates),
    ), local_refs


def bind_decision_refs(
    action: ConcludeAction | AbstainAction,
    local_refs: Mapping[str, str],
) -> ConcludeAction | AbstainAction:
    def bind(ref: str, kind: str, field: str) -> str:
        if not ref.startswith("local:"):
            return ref
        resolved = local_refs.get(ref)
        if resolved is None or not resolved.startswith(kind + ":"):
            problem = "NOT_FOUND" if resolved is None else "WRONG_TYPE"
            raise ReferenceIssue("DECISION_REF", problem, field, ref)
        return resolved

    if isinstance(action, AbstainAction):
        return action.model_copy(
            update={
                "blocking_unknown_refs": tuple(
                    bind(ref, "question", "blocking_unknown_refs")
                    for ref in action.blocking_unknown_refs
                )
            }
        )
    return action.model_copy(
        update={
            "selected_hypotheses": tuple(
                bind(ref, "hyp", "selected_hypotheses") for ref in action.selected_hypotheses
            ),
            "anchors": tuple(
                row.model_copy(
                    update={
                        "hypothesis_ref": bind(
                            row.hypothesis_ref, "hyp", f"anchors[{index}].hypothesis_ref"
                        ),
                    }
                )
                for index, row in enumerate(action.anchors)
            ),
            "alternatives": tuple(
                row.model_copy(
                    update={
                        "hypothesis_ref": bind(
                            row.hypothesis_ref, "hyp", f"alternatives[{index}].hypothesis_ref"
                        ),
                    }
                )
                for index, row in enumerate(action.alternatives)
            ),
        }
    )
