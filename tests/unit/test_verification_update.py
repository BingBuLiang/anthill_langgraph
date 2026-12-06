"""Domain checks for immutable revisions, source closure, and typed subjects."""

import pytest
from test_p4_a_1_open_goal_and_assessments import _case_and_scope, _host_env, _open_goal

from anthill.case.orchestration.assessment_projection import AssessmentContext, project_assessment
from anthill.case.orchestration.verification_update import Grounding, stage_verification_update
from anthill.contracts.errors import ContractViolation
from anthill.contracts.goals import SubmitVerificationUpdate


@pytest.fixture
def verifier_assignment():
    case, scope = _case_and_scope()
    _, assignment, _, _ = _host_env(case=case, scope=scope, goal=_open_goal(case.case_id, scope.scope_id))
    return assignment


def stage(assignment, payload, previous=None):
    def ground(ref, field):
        if ref == "ev:fixture":
            return Grounding(ref, evidence=(ref,), observations=("obs:one",), objects=("CE",))
        raise ContractViolation(f"UNDELIVERED_FIXTURE_REF: {field}")

    return stage_verification_update(
        assignment, SubmitVerificationUpdate(kind="SUBMIT_VERIFICATION_UPDATE", **payload),
        previous.assessments if previous else (), previous.cognition if previous else (),
        assignment.issued_at, ground, lambda _: None,
    )


def test_current_goal_judgment_binds_subject_and_revises_without_model_ids(verifier_assignment):
    goal = verifier_assignment.goal.model_copy(update={
        "mechanism_subject": "hyp:assigned", "mechanism_revision": 5,
    })
    assignment = verifier_assignment.model_copy(update={"goal": goal})
    judgment = {"judgment": "PROVISIONAL", "rationale": "The interface is operational.",
                "basis_refs": ["ev:fixture"]}
    first = stage(assignment, {"assessments": [judgment]})
    [original] = first.assessments
    assert not first.aliases and original.direct_goal_answer
    assert original.assignment_ref == assignment.assignment_ref and original.goal_id == goal.goal_id
    assert original.argument.subject_ref == goal.subject_ref
    assert original.argument.mechanism_revision == goal.mechanism_revision
    assert stage(assignment, {"assessments": [judgment]}, first) == first

    replacement = {**judgment, "rationale": "The operational state leaves forwarding unresolved."}
    _, revised = stage(assignment, {"assessments": [replacement]}, first).assessments
    assert revised.previous_assessment_ref == original.assessment_id
    assert revised.assessment_id != original.assessment_id and revised.premise_id == original.premise_id


def test_replay_revision_and_withdrawal_preserve_immutable_history(verifier_assignment):
    payload = {
        "conditions": [{"ref": "local:p", "statement": "An interface is operational.",
                        "role": "NECESSARY"}],
        "assessments": [{"ref": "local:a", "subject": "local:p", "judgment": "SUPPORTED",
                         "basis_refs": ["ev:fixture"], "rationale": "The interface state is up."}],
    }
    first = stage(verifier_assignment, payload)
    replay = stage(verifier_assignment, payload, first)
    assert replay == first
    condition, = first.cognition
    revision = stage(verifier_assignment, {
        "conditions": [{"ref": "local:revised", "statement": "The interface forwards this traffic.",
                        "role": "NECESSARY", "supersedes": condition.ref}],
    }, first)
    context = AssessmentContext(
        verifier_assignment.granted_scope.revision, True, evidence={"ev:fixture": "obs:one"},
    )
    projection = project_assessment(
        verifier_assignment, revision.assessments, context, cognition=revision.cognition,
    )
    assert not projection.applicable_assessment_refs
    assert projection.excluded_assessments[first.assessments[0].assessment_id] == (
        "VERIFICATION_DEPENDENCY_NOT_CURRENT",
    )
    withdrawn = stage(verifier_assignment, {
        "retract_refs": [revision.aliases["local:revised"]],
    }, revision)
    assert withdrawn.cognition[-1].withdrawn
    assert stage(verifier_assignment, {
        "retract_refs": [revision.aliases["local:revised"]],
    }, withdrawn).cognition == withdrawn.cognition


@pytest.mark.parametrize(("payload", "code"), [
    ({"claims": [
        {"ref": "local:c1", "statement": "Claim one.", "basis_refs": ["local:c2"]},
        {"ref": "local:c2", "statement": "Claim two.", "basis_refs": ["local:c1"]},
    ]}, "CYCLIC_VERIFICATION_UPDATE"),
    ({"conditions": [
        {"ref": "local:c", "statement": "Unapproved replacement.", "role": "NECESSARY",
         "supersedes": "claim:other-assignment"},
    ]}, "INVALID_VERIFICATION_REVISION"),
    ({"assessments": [
        {"ref": "local:a", "subject": "hypothesis:unrelated", "judgment": "SUPPORTED",
         "basis_refs": ["ev:fixture"], "rationale": "Independent material."},
    ]}, "INVALID_VERIFICATION_SUBJECT"),
])
def test_invalid_dependency_and_owner_references_are_rejected(verifier_assignment, payload, code):
    with pytest.raises(ContractViolation, match=code):
        stage(verifier_assignment, payload)


@pytest.mark.parametrize("trusted_facts", [True, False])
def test_comparison_direct_basis_requires_a_fact_for_each_participant(
    verifier_assignment, trusted_facts,
):
    objects = ("interface:CE:eth1", "interface:ISP:eth1")
    bound = verifier_assignment.model_copy(update={
        "goal": verifier_assignment.goal.model_copy(update={"object_refs": objects}),
    })
    evidence = {
        f"ev:{index}": Grounding(
            f"ev:{index}", evidence=(f"ev:{index}",), observations=(f"obs:{index}",),
            objects=(subject,), comparison_objects=(subject,) if trusted_facts else (),
        )
        for index, subject in enumerate(objects)
    }

    def evaluate():
        return stage_verification_update(
            bound, SubmitVerificationUpdate(
                kind="SUBMIT_VERIFICATION_UPDATE", assessments=[{
                    "ref": "local:a",
                    "judgment": "REFUTED", "basis_refs": tuple(evidence),
                    "rationale": "Each interface has a different administrative state.",
                }],
            ), (), (), bound.issued_at, lambda ref, _: evidence[ref], lambda _: None,
        )

    if not trusted_facts:
        with pytest.raises(ContractViolation, match="COMPARISON_PARTICIPANTS_NOT_GROUNDED"):
            evaluate()
        return
    update = evaluate()
    assert not update.cognition
    assert update.assessments[0].argument.observation_refs == ("obs:0", "obs:1")


def test_unobserved_object_cannot_ground_a_refutation_or_critique(verifier_assignment):
    undeclared_absence = {
        "ref": "local:a", "judgment": "REFUTED",
        "rationale": "No data on the allocated interface.", "absence_domain": "interfaces",
    }
    with pytest.raises(ContractViolation, match="ASSESSMENT_REQUIRES_FIELD_EVIDENCE"):
        stage(verifier_assignment, {"assessments": [undeclared_absence]})
    with pytest.raises(ContractViolation, match="ASSESSMENT_ABSENCE_NOT_COVERED"):
        stage(verifier_assignment, {"assessments": [{
            **undeclared_absence, "basis_refs": ["ev:fixture"],
        }]})
    with pytest.raises(ContractViolation, match="GOAL_CRITIQUE_REQUIRES_REFUTED_PREMISE"):
        stage(verifier_assignment, {"leads": [{
            "ref": "local:invalid", "statement": "No data on the allocated interface.",
            "basis_refs": ["ev:fixture"], "goal_critique": "GOAL_PREMISE_INVALID",
        }]})


@pytest.mark.parametrize(("source", "same_assignment", "authorized"), [
    ("obs:old", False, True),
    ("obs:new", True, True),
    ("obs:new", False, False),
    ("obs:new", False, True),
])
def test_conflict_review_requires_independent_new_grounded_material(
    verifier_assignment, source, same_assignment, authorized,
):
    prior = stage_verification_update(
        verifier_assignment, SubmitVerificationUpdate(
            kind="SUBMIT_VERIFICATION_UPDATE",
            assessments=[{
                "ref": "local:old", "subject": "interpretation:fixture",
                "judgment": "REFUTED", "basis_refs": ["ev:old"],
                "rationale": "The earlier recorded observation contradicts the statement.",
                "premise_conflict": {
                    "invalidated_ref": "interpretation:fixture", "conflict_evidence_refs": ["ev:old"],
                },
            }],
        ), (), (), verifier_assignment.issued_at,
        lambda ref, _: Grounding(ref, evidence=(ref,), observations=("obs:old",)),
        lambda _: 1, claim_subject=lambda _: ("The primary path forwards the traffic.", 1),
    )
    [conflict] = prior.assessments
    assignment = verifier_assignment.model_copy(update={
        "assignment_ref": verifier_assignment.assignment_ref if same_assignment else "assignment:independent",
    })
    update = SubmitVerificationUpdate(kind="SUBMIT_VERIFICATION_UPDATE", assessments=[{
        "ref": "local:review", "subject": "interpretation:fixture", "judgment": "SUPPORTED",
        "basis_refs": ["ev:new"], "rationale": "The additional path sample supports the statement.",
        "reviewed_conflict_refs": [conflict.assessment_id],
    }])

    def review():
        return stage_verification_update(
            assignment, update, (), (), assignment.issued_at,
            lambda ref, _: Grounding(ref, evidence=(ref,), observations=(source,)),
            lambda _: 1, claim_subject=lambda _: ("The primary path forwards the traffic.", 1),
            reviewable_conflicts={conflict.assessment_id: conflict} if authorized else {},
        )

    if source == "obs:old" or same_assignment or not authorized:
        with pytest.raises(ContractViolation, match="INVALID_CONFLICT_REVIEW"):
            review()
        return
    [checked] = review().assessments
    assert checked.argument.reviewed_conflict_refs == (conflict.assessment_id,)
    assert checked.argument.observation_refs == ("obs:new",)


@pytest.mark.parametrize(("symptoms", "change", "effect"), [
    (("one",), {}, None),
    (("one",), {"claims_causal_effect": False}, None),
    (("one",), {"claims_causal_effect": True}, "one"),
    (("one", "two"), {"claims_causal_effect": True, "target_symptom_indices": [1]}, "two"),
    (("one", "two"), {"claims_causal_effect": True}, "REJECT"),
    (("one",), {"claims_causal_effect": True, "judgment": "PROVISIONAL"}, "REJECT"),
    (("one",), {"claims_causal_effect": True, "subject": "local:part"}, "REJECT"),
    ((), {"claims_causal_effect": True}, "REJECT"),
])
def test_explicit_causal_effect_uses_assigned_symptom_order(
    verifier_assignment, symptoms, change, effect
):
    assignment = verifier_assignment.model_copy(
        update={
            "goal": verifier_assignment.goal.model_copy(
                update={
                    "mechanism_subject": "h",
                    "mechanism_revision": 2,
                    "verification_scope": "FULL_MECHANISM",
                    "causal_scope": "ACTUAL_FAULT_CONTRIBUTION",
                }
            ),
        }
    )
    action = SubmitVerificationUpdate.model_validate(
        {
            "kind": "SUBMIT_VERIFICATION_UPDATE",
            "conditions": [
                {
                    "ref": "local:part",
                    "statement": "One participant is reachable.",
                    "role": "SUPPORTING",
                }
            ],
            "assessments": [
                {
                    "ref": "local:a",
                    "judgment": "SUPPORTED",
                    "basis_refs": ["ev:test"],
                    "rationale": "The observation supports the proposition.",
                    **change,
                }
            ],
        }
    )

    def evaluate():
        return stage_verification_update(
            assignment, action, (), (), assignment.issued_at,
            lambda ref, _: Grounding(ref, evidence=(ref,), observations=("obs:test",)),
            lambda _: None, symptoms,
        )

    if effect == "REJECT":
        with pytest.raises(ContractViolation):
            evaluate()
    else:
        assert evaluate().assessments[0].argument.causal_effect_ref == effect
        if effect:
            assignment = assignment.model_copy(update={
                "allow_decisive_claims": True,
                "goal": assignment.goal.model_copy(update={"causal_scope": "POSSIBLE_CAUSE"}),
            })
            with pytest.raises(ContractViolation, match="INVALID_VERIFICATION_CAUSAL_EFFECT"):
                evaluate()
