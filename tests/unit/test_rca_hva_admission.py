"""Independent mechanism admission, including full counterexamples and selected targets."""

from types import SimpleNamespace

import pytest

from anthill.case.orchestration.report_admission import (
    report_ref, require_independent_reports,
)
from anthill.contracts.cognition import BoundRef
from anthill.contracts.errors import ContractViolation
from anthill.contracts.goals import GoalResolutionStatus, VerificationReport


def sample():
    hypothesis = SimpleNamespace(mechanism_version=1, mechanism="fault", fault_targets=("r1",))
    state = SimpleNamespace(hypothesis={"h": hypothesis, "other": hypothesis}.get, claims={})
    session = SimpleNamespace(
        epistemic=state, case=SimpleNamespace(case_id="c", task=SimpleNamespace(revision=1)),
        completed_reports={}, scope=SimpleNamespace(revision=1), trace=SimpleNamespace(events=[]),
    )
    return session


def add(session, identity, *, target="h", verdict="SUPPORTED", grounded=True, delivered=True, **changes):
    ref = report_ref(identity)
    report = VerificationReport(
        report_ref=ref, assignment_ref=identity, goal_id=identity, case_id="c",
        conclusion=verdict, coverage="FULL_MECHANISM", target_ref=target, target_version=1,
        mechanism="fault", fault_targets=("r1",), scope_revision=1, task_revision=1,
        rationale="Observed policy", agent_reported=True, execution_outcome="COMPLETED",
        rounds=1, answer="Observed", decision_impact="Resolve", stop_reason="AGENT_REPORTED",
        status=GoalResolutionStatus.UNRESOLVED,
        material=(BoundRef(ref="ev:1", version="one"),) if grounded else (),
    ).model_copy(update=changes)
    session.completed_reports[identity] = report
    if delivered:
        session.trace.events.append({"kind": "verification_report_delivered",
                                     "payload": {"report_ref": ref}})
    return ref


def resolve(ref, field):
    if ref == "ev:1":
        return "one"
    raise ContractViolation("Unknown material")


def test_explicit_delivery_and_support_for_each_selected_mechanism():
    session = sample()
    first = add(session, "first")
    second = add(session, "second", target="other")
    require_independent_reports(session, ("h",), (first,), resolve)
    with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
        require_independent_reports(session, ("h", "other"), (first,), resolve)
    require_independent_reports(session, ("h", "other"), (first, second), resolve)
    with pytest.raises(ContractViolation, match="RCA_INVALID_REPORT_REFERENCE"):
        require_independent_reports(session, ("h",), (first, second), resolve)


@pytest.mark.parametrize("changes", [
    {"delivered": False}, {"grounded": False}, {"target": "other"},
    {"verdict": "PROVISIONAL"}, {"coverage": "PREMISE_ONLY"},
    {"target_version": 2}, {"mechanism": "other"}, {"fault_targets": ("r2",)},
    {"scope_revision": 0}, {"execution_outcome": "PARTIAL"},
    {"material": (BoundRef(ref="ev:1", version="old"),)},
])
def test_inapplicable_report_cannot_settle_a_mechanism(changes):
    session = sample()
    ref = add(session, "verification", **changes)
    with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
        require_independent_reports(session, ("h",), (ref,), resolve)


def test_direct_full_refutation_requires_explicit_independent_review():
    session = sample()
    support = add(session, "original")
    local = add(session, "local", verdict="REFUTED", coverage="PREMISE_ONLY")
    require_independent_reports(session, ("h",), (support,), resolve)
    counter = add(session, "counter", verdict="REFUTED")
    unrelated_review = add(session, "bad-review", reviewed_report_refs=(local,))
    for ref in (support, unrelated_review):
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
            require_independent_reports(session, ("h",), (ref,), resolve)
    review = add(session, "review", reviewed_report_refs=(counter,))
    require_independent_reports(session, ("h",), (review,), resolve)
