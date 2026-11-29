"""Contract tests for replay over explicit material snapshots."""

from dataclasses import replace
from typing import Any

import pytest
from test_p4_a_1_open_goal_and_assessments import NOW, _case_and_scope, _host_env, _open_goal

from anthill.case.orchestration.assessment_aggregation import (
    AssessmentContext,
    aggregate_assessment,
    direct_assessment_scope,
)
from anthill.contracts.goals import (
    AssessmentProposal,
    AssessmentRecord,
    LocalAssessmentJudgment,
    PremiseRole,
    VerificationAssignment,
)

SCOPE = "CE–ISP OSPF adjacency during the investigation"
TARGET = "MTU rejection contributed to the CE–ISP adjacency failure."


def assignment(*, tier=3, scope="ACTUAL_FAULT_CONTRIBUTION", statement=TARGET):
    case, granted = _case_and_scope()
    goal = _open_goal(case.case_id, granted.scope_id).model_copy(
        update={
            "question": statement,
            "assessment_tier": tier,
            "assessment_scope": SCOPE if tier else None,
            "causal_scope": scope if tier == 3 else None,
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
    status: LocalAssessmentJudgment = "SUPPORTED",
    *,
    previous: AssessmentRecord | None = None,
    **fields: Any,
):
    if status != "UNRESOLVED":
        fields.setdefault("span_refs", (f"span:{ref}:{revision}",))
    item = AssessmentProposal(
        statement=fields.pop("statement", ref),
        premise_role=role,
        assessment=status,
        tier=grant.goal.assessment_tier,
        causal_scope=grant.goal.causal_scope,
        conclusion_scope=SCOPE,
        explanation="The cited material is scoped to the premise.",
        coverage_explanation="The fixture explicitly covers the relevant field and event.",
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


def causal_rows(grant, *, witness=True, rival="REFUTED"):
    return (
        record(grant, "mtu", 1),
        record(grant, "neighbor", 2, "STRUCTURAL"),
        record(grant, "check", 3, "MECHANISM_CONDITION"),
        record(
            grant,
            "event",
            4,
            "MECHANISM_WITNESS",
            "SUPPORTED" if witness else "UNRESOLVED",
            witness_kind="EVENT",
            requires_premise_refs=("neighbor", "check"),
        ),
        record(
            grant,
            "loss",
            5,
            "RIVAL_EXPLANATION",
            "REFUTED" if rival == "REFUTED" else "UNRESOLVED",
            necessity="AUXILIARY",
            rival_relation="DEFEATER",
            rival_disposition=rival,
        ),
    )


@pytest.mark.parametrize(
    ("tier", "role", "expected"),
    [
        (1, "FACTUAL", "SUPPORTED"),
        (2, "FACTUAL", "PROVISIONAL"),
        (2, "STRUCTURAL", "SUPPORTED"),
        (None, "FACTUAL", "PROVISIONAL"),
    ],
)
def test_tier_gate_requires_an_exact_observed_fact_or_relationship(tier, role, expected):
    grant = assignment(tier=tier, statement="The stated network property holds.")
    rows = (record(grant, "target", 1, role, statement=grant.goal.question),)
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.status == expected
    assert result.formal_status == "UNKNOWN"
    assert result.authority == "agent"


def test_unclassified_goal_does_not_inherit_premise_classification_or_invent_scope():
    grant = assignment(tier=None, statement="The stated network property holds.")
    row = record(grant, "target", 1, statement=grant.goal.question)
    row = row.model_copy(update={"proposal": row.proposal.model_copy(update={"tier": 1})})
    result = aggregate_assessment(grant, (row,), snapshot((row,)))
    assert direct_assessment_scope(grant.goal) is None
    assert result.status == "PROVISIONAL"
    assert "TARGET_CLASSIFICATION_REQUIRED" in result.reason_codes
    assert result.tier is None
    assert result.scope is None
    assert result.formal_status == "UNKNOWN"


def test_only_refuting_the_target_can_refute_without_a_trusted_implication():
    grant = assignment(tier=1, statement="CE.eth0 reports MTU 1500.")
    direct = record(grant, "target", 1, status="REFUTED", statement=grant.goal.question)
    aux = record(grant, "aux", 2, status="REFUTED", necessity="AUXILIARY")
    symptom = record(grant, "symptom", 3, status="REFUTED")
    rows = (direct, aux, symptom)
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.status == "REFUTED"
    assert result.basis_assessment_refs == (direct.assessment_id,)
    assert aggregate_assessment(grant, (aux, symptom), snapshot(rows)).status == "UNDETERMINED"


@pytest.mark.parametrize(
    ("scope", "witness", "rival", "expected", "reason"),
    [
        ("POSSIBLE_CAUSE", False, "UNRESOLVED", "SUPPORTED", None),
        (
            "ACTUAL_FAULT_CONTRIBUTION",
            False,
            "REFUTED",
            "PROVISIONAL",
            "ACTUAL_MECHANISM_WITNESS_REQUIRED",
        ),
        (
            "ACTUAL_FAULT_CONTRIBUTION",
            True,
            "UNRESOLVED",
            "PROVISIONAL",
            "MATERIAL_RIVAL_UNRESOLVED",
        ),
        ("ACTUAL_FAULT_CONTRIBUTION", True, "REFUTED", "SUPPORTED", None),
        (
            "PRIMARY_CAUSE",
            True,
            "REFUTED",
            "PROVISIONAL",
            "RELATIVE_CONTRIBUTION_WITNESS_REQUIRED",
        ),
        ("SOLE_CAUSE", True, "REFUTED", "PROVISIONAL", "EXCLUSIVITY_NOT_ESTABLISHED"),
        (
            "REPAIR_SUFFICIENCY",
            True,
            "REFUTED",
            "PROVISIONAL",
            "INDEPENDENT_REPAIR_VERIFICATION_REQUIRED",
        ),
    ],
)
def test_tier_three_uses_causal_scope_gate(scope, witness, rival, expected, reason):
    statement = (
        "MTU rejection is a possible cause of the failure."
        if scope == "POSSIBLE_CAUSE"
        else TARGET
    )
    grant = assignment(scope=scope, statement=statement)
    rows = causal_rows(grant, witness=witness, rival=rival)
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.status == expected
    if reason:
        assert reason in result.reason_codes
    assert result == aggregate_assessment(grant, tuple(reversed(rows)), snapshot(rows))


@pytest.mark.parametrize(
    ("left", "right", "global_state", "expected", "branch"),
    [
        ("SUPPORTED", "UNRESOLVED", "UNRESOLVED", "PROVISIONAL", None),
        ("SUPPORTED", "UNRESOLVED", "SUPPORTED", "SUPPORTED", "left"),
        ("REFUTED", "SUPPORTED", "SUPPORTED", "SUPPORTED", "right"),
        ("REFUTED", "UNRESOLVED", "SUPPORTED", "PROVISIONAL", None),
        ("REFUTED", "REFUTED", "SUPPORTED", "PROVISIONAL", None),
    ],
)
def test_and_or_branches_do_not_supply_world_completeness(
    left, right, global_state, expected, branch
):
    grant = assignment()
    fact, structure, _, _, rival = causal_rows(grant)
    structure = record(grant, "neighbor", 2, "STRUCTURAL", global_state)
    rows = (
        fact,
        structure,
        rival,
        record(
            grant,
            "left-check",
            6,
            "MECHANISM_CONDITION",
            left,
            necessity="SUFFICIENT_BRANCH",
            alternative_group="left",
        ),
        record(
            grant,
            "right-check",
            7,
            "MECHANISM_CONDITION",
            right,
            necessity="SUFFICIENT_BRANCH",
            alternative_group="right",
        ),
        record(
            grant,
            "left-event",
            8,
            "MECHANISM_WITNESS",
            "SUPPORTED",
            witness_kind="EVENT",
            requires_premise_refs=("neighbor", "left-check"),
            necessity="SUFFICIENT_BRANCH",
            alternative_group="left",
        ),
        record(
            grant,
            "right-event",
            9,
            "MECHANISM_WITNESS",
            "SUPPORTED",
            witness_kind="EVENT",
            requires_premise_refs=("neighbor", "right-check"),
            necessity="SUFFICIENT_BRANCH",
            alternative_group="right",
        ),
    )
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert (result.status, result.selected_branch) == (expected, branch)
    if left == right == "REFUTED":
        assert "CANDIDATE_BRANCHES_REFUTED" in result.reason_codes


def test_cross_branch_dependencies_and_same_source_relabeling_cannot_supply_witness():
    grant = assignment()
    fact, structure, check, event, rival = causal_rows(grant)
    wrong_branch = record(
        grant,
        "other-check",
        6,
        "MECHANISM_CONDITION",
        necessity="SUFFICIENT_BRANCH",
        alternative_group="other",
    )
    unrelated = record(
        grant,
        "bad-event",
        7,
        "MECHANISM_WITNESS",
        witness_kind="EVENT",
        requires_premise_refs=("neighbor", "other-check"),
        necessity="SUFFICIENT_BRANCH",
        alternative_group="target",
    )
    rows = (fact, structure, check, rival, wrong_branch, unrelated)
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.status == "PROVISIONAL"
    assert "INVALID_PREMISE_DEPENDENCY" in result.reason_codes
    rows = (fact, structure, check, rival, event)
    context = snapshot(rows)
    aliased = replace(context, spans={**context.spans, "span:event:4": "observation:check:3"})
    assert aggregate_assessment(grant, rows, aliased).status == "PROVISIONAL"


def test_dependency_and_conflict_replay_without_touching_history():
    grant = assignment()
    rows = causal_rows(grant)
    original = rows[1]
    negative = record(grant, "neighbor", 6, "STRUCTURAL", "REFUTED", previous=original)
    history = (*rows, negative)
    current = aggregate_assessment(grant, history, snapshot(history))
    assert current.status == "UNDETERMINED"
    assert current.blocking_conflict_refs == ("neighbor",)
    assert current.excluded_assessments["assessment:4"] == ("PREMISE_DEPENDENCY_NOT_SUPPORTED",)
    context = snapshot(history, *negative.grounding_span_refs)
    context = replace(
        context,
        material_issues={
            negative.grounding_span_refs[0]: "OBSERVATION_OUTSIDE_FRESHNESS_WINDOW",
        },
    )
    resolved = aggregate_assessment(grant, history, context)
    assert resolved.status == "SUPPORTED"
    assert not resolved.current_conflict_refs
    assert resolved.plan_revision == 6
    assert original.admitted_at == negative.admitted_at == NOW
    assert "OBSERVATION_OUTSIDE_FRESHNESS_WINDOW" in str(
        resolved.excluded_assessments[negative.assessment_id]
    )


def test_unrelated_auxiliary_conflict_does_not_block():
    grant = assignment()
    auxiliary = record(grant, "aux", 6, necessity="AUXILIARY")
    rows = (
        *causal_rows(grant),
        auxiliary,
        record(grant, "aux", 7, status="REFUTED", necessity="AUXILIARY", previous=auxiliary),
    )
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.status == "SUPPORTED"
    assert result.current_conflict_refs == ("aux",)
    assert not result.blocking_conflict_refs


@pytest.mark.parametrize("field", ["case_id", "assignment_ref", "goal_id", "case_revision"])
def test_cross_context_rows_are_excluded(field):
    grant = assignment()
    rows = causal_rows(grant)
    altered = rows[0].model_copy(update={field: 10 if field == "case_revision" else "other"})
    material = (*rows[1:], altered)
    result = aggregate_assessment(grant, material, snapshot(material))
    assert result.status != "SUPPORTED"
    assert result.excluded_assessments[altered.assessment_id] == (
        "ASSESSMENT_IDENTITY_MISMATCH",
    )



def test_factual_goal_cannot_treat_view_absence_as_proof_of_filtering():
    grant = assignment(
        tier=1,
        statement="Is the route absent from the post-policy view, confirming it was dropped by import policy?",
    )
    assert direct_assessment_scope(grant.goal) is None
    assert "TARGET_TIER_MISMATCH" in aggregate_assessment(
        grant, (), AssessmentContext(0, True),
    ).reason_codes


def test_legacy_absence_without_domain_uses_only_one_current_closed_domain():
    grant = assignment(tier=1, statement="The route is absent.")
    row = record(
        grant, "absence", 1, statement=grant.goal.question, span_refs=(),
        evidence_refs=("ev:one", "ev:two"),
    )
    evidence = {"ev:one": "obs:one", "ev:two": "obs:two"}
    context = AssessmentContext(0, True, evidence=evidence, absence_domains={"ev:one": "view:one"})
    assert aggregate_assessment(grant, (row,), context).status == "SUPPORTED"
    ambiguous = replace(context, absence_domains={"ev:one": "view:one", "ev:two": "view:two"})
    result = aggregate_assessment(grant, (row,), ambiguous)
    assert result.status != "SUPPORTED"
    assert "ABSENCE_COVERAGE_REQUIRED" in result.excluded_assessments[row.assessment_id]
    stale = replace(context, evidence={"ev:two": "obs:two"})
    assert aggregate_assessment(grant, (row,), stale).status != "SUPPORTED"


def test_absence_empty_plan_and_auxiliary_only_require_more():
    grant = assignment(tier=1, statement="The route is absent.")
    row = record(grant, "absence", 1, statement=grant.goal.question)
    result = aggregate_assessment(grant, (row,), snapshot((row,)))
    assert result.status == "UNDETERMINED"
    assert result.excluded_assessments[row.assessment_id] == ("ABSENCE_COVERAGE_REQUIRED",)
    assert "EMPTY_ASSESSMENT_PLAN" in aggregate_assessment(grant, (), snapshot(())).reason_codes
    aux = record(grant, "aux", 2, necessity="AUXILIARY")
    assert (
        "NO_REQUIRED_PREMISES"
        in aggregate_assessment(
            grant,
            (aux,),
            snapshot((aux,)),
        ).reason_codes
    )


def test_target_conjunct_is_actually_necessary_for_the_structured_goal():
    left, right = "CE.eth0 reports MTU 9000.", "ISP.eth0 reports MTU 1500."
    grant = assignment(tier=1, statement=f"{left} AND {right}")
    goal = grant.goal.model_copy(update={"assessment_conjuncts": (left, right)})
    grant = grant.model_copy(update={"goal": goal})
    rows = (
        record(grant, "ce", 1, status="REFUTED", statement=left),
        record(grant, "isp", 2, statement=right),
    )
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.status == "REFUTED"
    assert result.basis_assessment_refs == (rows[0].assessment_id,)
    changed = grant.model_copy(update={"goal": goal.model_copy(update={"question": right})})
    result = aggregate_assessment(changed, rows, snapshot(rows))
    assert "TARGET_CONJUNCTION_MISMATCH" in result.reason_codes
    assert result.status != "REFUTED"


def test_current_interpretation_revisions_must_match_the_admitted_closure():
    grant = assignment(tier=1, statement="CE.eth0 reports MTU 1500.")
    row = record(
        grant,
        "target",
        1,
        statement=grant.goal.question,
        interpretation_refs=("interpretation:1",),
        span_refs=(),
    )
    row = row.model_copy(
        update={
            "grounding_span_refs": ("span:1",),
            "interpretation_basis_digests": {"interpretation:1": "old"},
        }
    )
    context = replace(
        snapshot((row,)),
        interpretations={"interpretation:1": ("span:1",)},
        interpretation_basis_digests={"interpretation:1": "old"},
    )
    assert aggregate_assessment(grant, (row,), context).status == "SUPPORTED"
    changed = replace(context, interpretation_basis_digests={"interpretation:1": "new"})
    result = aggregate_assessment(grant, (row,), changed)
    assert result.status == "UNDETERMINED"
    assert result.excluded_assessments[row.assessment_id] == (
        "INTERPRETATION_BASIS_CHANGED:interpretation:1",
    )


def test_distinct_epochs_preserve_disagreement_without_inventing_current_state():
    grant = assignment(tier=1, statement="CE.eth0 reports MTU 1500.")
    positive = record(grant, "target", 1, statement=grant.goal.question)
    negative = record(
        grant, "target", 2, status="REFUTED", previous=positive, statement=grant.goal.question
    )
    rows = (positive, negative)
    context = replace(
        snapshot(rows),
        observation_devices={"observation:target:1": "CE", "observation:target:2": "CE"},
        observation_epochs={
            "observation:target:1": ("c1", "s1"),
            "observation:target:2": ("c1", "s2"),
        },
    )
    result = aggregate_assessment(grant, rows, context)
    assert result.status == "UNDETERMINED"
    assert result.conflict_reasons == {"target": ("OPPOSING_OBSERVATIONS_ACROSS_EPOCHS",)}


def test_one_state_sample_cannot_support_continuity():
    grant = assignment(tier=1, statement="The neighbor was continuously in ExStart.")
    row = record(grant, "target", 1, statement=grant.goal.question)
    result = aggregate_assessment(grant, (row,), snapshot((row,)))
    assert result.status == "UNDETERMINED"
    assert result.excluded_assessments[row.assessment_id] == (
        "CONTINUOUS_TARGET_COVERAGE_REQUIRED",
    )


def test_primary_contribution_needs_comparative_field_basis():
    grant = assignment(scope="PRIMARY_CAUSE")
    fact, structure, mechanism, _, rival = causal_rows(grant)
    witness = record(
        grant,
        "event",
        4,
        "MECHANISM_WITNESS",
        witness_kind="COMBINATION",
        relative_contribution="The observed dominant shares differ.",
        requires_premise_refs=("neighbor", "check"),
        span_refs=("span:event", "span:comparison"),
    )
    rows = (fact, structure, mechanism, witness, rival)
    assert aggregate_assessment(grant, rows, snapshot(rows)).status == "SUPPORTED"
    assert (
        aggregate_assessment(
            grant,
            rows,
            snapshot(rows, "span:comparison"),
        ).status
        == "PROVISIONAL"
    )


def test_rival_inside_an_unused_branch_does_not_block_other_mechanism():
    grant = assignment()
    fact, structure, _, _, global_rival = causal_rows(grant)
    rows = (
        fact,
        structure,
        global_rival,
        record(
            grant,
            "left-check",
            6,
            "MECHANISM_CONDITION",
            necessity="SUFFICIENT_BRANCH",
            alternative_group="left",
        ),
        record(
            grant,
            "left-event",
            7,
            "MECHANISM_WITNESS",
            witness_kind="EVENT",
            requires_premise_refs=("neighbor", "left-check"),
            necessity="SUFFICIENT_BRANCH",
            alternative_group="left",
        ),
        record(
            grant,
            "right-check",
            8,
            "MECHANISM_CONDITION",
            "UNRESOLVED",
            necessity="SUFFICIENT_BRANCH",
            alternative_group="right",
        ),
        record(
            grant,
            "right-rival",
            9,
            "RIVAL_EXPLANATION",
            "UNRESOLVED",
            necessity="SUFFICIENT_BRANCH",
            alternative_group="right",
            rival_relation="DEFEATER",
            rival_disposition="UNRESOLVED",
        ),
    )
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.status == "SUPPORTED"
    assert result.selected_branch == "left"
    assert result.rival_status["right-rival"] == "UNRESOLVED"


@pytest.mark.parametrize(
    "field", ["overall_assessment", "premises_complete", "mechanism_proven"]
)
def test_verifier_record_rejects_self_declared_overall_authority(field):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="extra_forbidden"):
        AssessmentProposal.model_validate(
            {
                "statement": "CE.eth0 reports MTU 1500.",
                "assessment": "UNRESOLVED",
                "explanation": "This is a local proposal.",
                field: True,
            }
        )
