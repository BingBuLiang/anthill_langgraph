"""Contract tests for replay over explicit material snapshots."""

from dataclasses import replace
from typing import Any

import pytest
from test_p4_a_1_open_goal_and_assessments import NOW, _case_and_scope, _host_env, _open_goal

from anthill.case.orchestration.assessment_projection import (
    AssessmentContext,
    project_assessment,
)
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    EvidenceAssessment,
    PremiseRole,
    VerificationAssignment,
)

SCOPE = "CE–ISP OSPF adjacency during the investigation"
TARGET = "MTU rejection contributed to the CE–ISP adjacency failure."


def assignment(*, causal_scope="ACTUAL_FAULT_CONTRIBUTION", statement=TARGET):
    case, granted = _case_and_scope()
    goal = _open_goal(case.case_id, granted.scope_id).model_copy(
        update={
            "question": statement,
            "assessment_scope": SCOPE,
            "causal_scope": causal_scope,
        }
    )
    _, grant, _, _ = _host_env(case=case, scope=granted, goal=goal)
    assert isinstance(grant, VerificationAssignment)
    return grant


def record(
    grant: VerificationAssignment,
    ref: str,
    revision: int,
    role: PremiseRole = "FACTUAL",
    status: EvidenceAssessment = "SUPPORTED",
    *,
    previous: AssessmentRecord | None = None,
    direct: bool = False,
    **fields: Any,
):
    if status != "UNDETERMINED":
        fields.setdefault("span_refs", (f"span:{ref}:{revision}",))
    item = AssessmentPremise(
        statement=fields.pop("statement", grant.goal.question if direct else ref),
        premise_role=role,
        assessment=status,
        causal_scope=grant.goal.causal_scope,
        conclusion_scope=grant.goal.assessment_scope,
        explanation="The cited material is scoped to the premise.",
        **fields,
    )
    return AssessmentRecord(
        assessment_id=f"assessment:{revision}",
        premise_id=ref,
        plan_revision=revision,
        case_id=grant.goal.case_id,
        goal_id=grant.goal.goal_id,
        assignment_ref=grant.assignment_ref,
        producer_ref=grant.assignment_ref,
        case_revision=grant.goal.diagnosis_revision,
        scope_revision=grant.granted_scope.revision,
        proposal=item,
        admitted_at=NOW,
        previous_assessment_ref=previous.assessment_id if previous else None,
        grounding_span_refs=item.span_refs,
        direct_goal_answer=direct,
    )


def snapshot(rows, *excluded):
    return AssessmentContext(
        0,
        True,
        spans={
            span: span.replace("span:", "observation:")
            for row in rows
            for span in row.grounding_span_refs
            if span not in excluded
        },
    )


@pytest.mark.parametrize("state", ["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"])
def test_same_mixed_local_states_allow_every_explicit_goal_state(state):
    grant = assignment()
    local = (
        record(grant, "mechanism", 1),
        record(grant, "competing cause", 2, status="UNDETERMINED"),
        record(grant, "target", 3, statement=grant.goal.question),
    )
    local_only = project_assessment(grant, local, snapshot(local))
    assert local_only.status is None
    assert local_only.basis_assessment_refs == ()
    assert local[1].assessment_id in local_only.applicable_assessment_refs

    direct = record(
        grant, "whole", 4, status=state, direct=True,
        requires_premise_refs=("mechanism", "competing cause"),
        limitations=("The competing cause has not been ruled out.",),
    )
    both = (*local, direct)
    result = project_assessment(grant, both, snapshot(both))
    assert result.status == state
    assert result.basis_assessment_refs == (direct.assessment_id,)
    assert result.limitations == direct.proposal.limitations
    assert result.explanation == direct.proposal.explanation


def test_revision_preserves_both_bases_and_never_falls_back_to_older_assessment():
    grant = assignment()
    first = record(grant, "whole", 1, status="PROVISIONAL", direct=True)
    second = record(
        grant, "whole", 2, status="REFUTED", direct=True, previous=first,
        span_refs=(*first.grounding_span_refs, "span:counter"),
    )
    third = record(grant, "whole", 3, status="UNDETERMINED", direct=True, previous=second)
    rows = (first, second)
    result = project_assessment(grant, rows, snapshot(rows))
    assert result.status == "REFUTED"
    assert result.applicable_assessment_refs == (second.assessment_id,)
    assert set(second.grounding_span_refs) <= result.material_observation_refs.keys()

    expired = project_assessment(grant, rows, snapshot(rows, "span:counter"))
    assert expired.status is None
    assert expired.excluded_assessments[second.assessment_id] == (
        "SPAN_NOT_CURRENT:span:counter",
    )
    assert not expired.basis_assessment_refs

    assert project_assessment(grant, (*rows, third), snapshot(rows)).status == "UNDETERMINED"


def test_unavailable_interpretation_or_changed_digest_excludes_only_its_assessment():
    grant = assignment()
    direct = record(grant, "whole", 1, direct=True, interpretation_refs=("i",))
    direct = direct.model_copy(update={"interpretation_basis_digests": {"i": "original"}})
    local = record(grant, "local", 2)
    rows = (direct, local)
    snapshot_now = replace(
        snapshot(rows), interpretations={"i": direct.grounding_span_refs},
        interpretation_basis_digests={"i": "original"},
    )
    assert project_assessment(grant, rows, snapshot_now).status == "SUPPORTED"
    changed = replace(snapshot_now, interpretation_basis_digests={"i": "changed"})
    result = project_assessment(grant, rows, changed)
    assert result.status is None
    assert result.excluded_assessments[direct.assessment_id] == ("INTERPRETATION_BASIS_CHANGED:i",)
    assert result.applicable_assessment_refs == (local.assessment_id,)


def test_invalid_revision_cannot_supersede_and_changed_scope_makes_basis_inapplicable():
    grant = assignment()
    first = record(grant, "whole", 1, direct=True)
    foreign = record(grant, "whole", 2, direct=True, status="REFUTED")
    rows = (first, foreign)
    result = project_assessment(grant, rows, snapshot(rows))
    assert result.status == "SUPPORTED"
    assert result.excluded_assessments[foreign.assessment_id] == ("ASSESSMENT_REVISION_MISMATCH",)
    stale = project_assessment(grant, rows, replace(snapshot(rows), assignment_applicable=False))
    assert stale.status is None
    assert "ASSESSMENT_CONTEXT_CHANGED" in stale.reason_codes


def test_old_record_cannot_enter_current_history():
    from pydantic import ValidationError

    grant = assignment()
    row = record(grant, "premise", 1, status="UNDETERMINED")
    raw = row.model_dump(mode="json")
    raw["proposal"]["assessment"] = "UNRESOLVED"
    with pytest.raises(ValidationError, match="proposal.assessment"):
        AssessmentRecord.model_validate(raw)
