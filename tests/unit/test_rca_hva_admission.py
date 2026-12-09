"""Independent mechanism admission, including full counterexamples and selected targets."""

from types import SimpleNamespace

import pytest

from anthill.case.orchestration import report_admission
from anthill.case.orchestration.report_admission import (
    report_ref,
    report_wire,
    require_independent_reports,
)
from anthill.contracts.cognition import BoundRef
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.goals import VerificationReport


def sample():
    hypothesis = SimpleNamespace(mechanism_version=1, mechanism="fault", fault_targets=("r1",))
    state = SimpleNamespace(hypothesis={"h": hypothesis, "other": hypothesis}.get, claims={})
    session = SimpleNamespace(
        epistemic=state, case=SimpleNamespace(case_id="c", task=SimpleNamespace(revision=1)),
        completed_reports={}, scope=SimpleNamespace(revision=1), trace=SimpleNamespace(events=[]),
    )
    return session


def add(
    session, identity, *, target="h", verdict="SUPPORTED", grounded=True, delivered=True, **changes,
):
    ref = report_ref(identity)
    report = VerificationReport(
        report_ref=ref, assignment_ref=identity, goal_id=identity, case_id="c",
        conclusion=verdict, coverage="FULL_MECHANISM", target_ref=target, target_version=1,
        mechanism="fault", fault_targets=("r1",), scope_revision=1, task_revision=1,
        rationale="Observed policy", agent_reported=True, execution_outcome="COMPLETED",
        rounds=1, answer="Observed", decision_impact="Resolve", stop_reason="AGENT_REPORTED",
        material=(BoundRef(ref="ev:1", version="one"),) if grounded else (),
    ).model_copy(update=changes)
    session.completed_reports[identity] = report
    session.trace.events.append({
        "kind": "verification_report", "payload": report.model_dump(mode="json"),
    })
    if delivered:
        session.trace.events.append({"kind": "verification_report_delivered",
                                     "payload": report_wire(report)})
    return ref


def resolve(ref, field):
    if ref == "ev:1":
        return "one"
    raise ContractViolation("Unknown material")


@pytest.fixture(autouse=True)
def verified_producer_fixture(monkeypatch):
    """Isolate response selection; persistence authentication has separate integration tests."""
    def authority(session, tx, report, state, events):
        if not report_admission._current_subject(
            report, state, session.scope.revision, session.case.task.revision,
        ):
            return "STALE"
        return "CURRENT"

    monkeypatch.setattr(report_admission, "_report_authority", authority)


def require(session, selected, refs, material=resolve):
    tx = SimpleNamespace(diagnosis_events=lambda _: tuple(session.trace.events))
    require_independent_reports(session, selected, refs, material, tx=tx)


def test_explicit_delivery_and_support_for_each_selected_mechanism():
    session = sample()
    first = add(session, "first")
    second = add(session, "second", target="other")
    require(session, ("h",), (first,))
    with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
        require(session, ("h", "other"), (first,))
    require(session, ("h", "other"), (first, second))
    with pytest.raises(ContractViolation, match="RCA_INVALID_REPORT_REFERENCE"):
        require(session, ("h",), (first, second))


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
        require(session, ("h",), (ref,))


def test_direct_full_refutation_requires_explicit_independent_review():
    session = sample()
    support = add(session, "original")
    local = add(session, "local", verdict="REFUTED", coverage="PREMISE_ONLY")
    require(session, ("h",), (support,))
    counter = add(session, "counter", verdict="REFUTED")
    unrelated_review = add(session, "bad-review", reviewed_report_refs=(local,))
    for ref in (support, unrelated_review):
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
            require(session, ("h",), (ref,))
    review = add(session, "review", reviewed_report_refs=(counter,))
    require(session, ("h",), (review,))


def test_valid_hidden_counter_cannot_disappear_from_admission_or_leak_through_review():
    session = sample()
    support = add(session, "original")
    hidden = add(session, "secret-counter", verdict="REFUTED",
                 material=(BoundRef(ref="ev:counter", version="one"),), delivered=False)
    review = add(session, "review", reviewed_report_refs=(hidden,))

    def recipient(ref, field):
        if ref == "ev:counter":
            raise PermissionDenied("private")
        return resolve(ref, field)

    assert not report_admission.report_disclosable(
        session, session.completed_reports["review"], recipient,
    )
    for selected in (support, review):
        with pytest.raises(
            ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED",
        ) as raised:
            require(session, ("h",), (selected,), recipient)
        assert hidden not in str(raised.value) and "ev:counter" not in str(raised.value)


def test_identity_only_delivery_is_not_adoption_authority():
    session = sample()
    support = add(session, "original", delivered=False)
    session.trace.events.append({"kind": "verification_report_delivered",
                                 "payload": {"report_ref": support}})
    with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
        require(session, ("h",), (support,))
