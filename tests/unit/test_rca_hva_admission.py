from datetime import datetime, timezone

import pytest

from anthill.case.orchestration.decision_admission import require_independent_assessments
from anthill.contracts.context_pack import EpistemicStateSummary, HypothesisAssessmentAudit, HypothesisStateSummary
from anthill.contracts.errors import ContractViolation
from anthill.contracts.explanation import HypothesisBasis
from anthill.contracts.goals import AssessmentHypothesisRelation, AssessmentPremise, AssessmentRecord
from anthill.diagnosis.general_diagnosis.supervisor import Hypothesis


def sample():
    claim = AssessmentRecord(
        assessment_id="a", case_id="c", goal_id="g", assignment_ref="v", producer_ref="hva",
        case_revision=1, scope_revision=1, admitted_at=datetime.now(timezone.utc),
        proposal=AssessmentPremise(statement="mechanism", assessment="SUPPORTED", explanation="observed",
            hypothesis_relations=(AssessmentHypothesisRelation(hypothesis_ref="h", relation="SUPPORTS", explanation="mechanism holds"),)),
    )
    hypothesis = Hypothesis(ref="h", mechanism="fault", rationale="observed", fault_targets=("r1",),
                            supports=(HypothesisBasis(meaning="support", basis_ids=("a",)),))
    state = EpistemicStateSummary(hypotheses=(HypothesisStateSummary(ref="h", assessment="RETAINED"),))
    return dict(selected=(hypothesis,), records={"a": claim}, delivered={"a"}, material={"a": ("e",)},
                bindings={"v": {"h": ("fault", frozenset({"r1"}))}},
                binding_revisions={"v": {"h": 1}}, projected=state)


def test_delivered_applicable_positive_support_is_accepted():
    require_independent_assessments(**sample())


@pytest.mark.parametrize("change", ["undelivered", "stale", "ungrounded", "empty_material", "unrelated", "hypothesis_refuted", "refuted", "provisional", "conflict", "wrong_hypothesis", "changed_mechanism", "changed_target", "changed_back"])
def test_missing_or_inapplicable_support_is_rejected(change):
    args = sample()
    hypothesis = args["selected"][0]
    record = args["records"]["a"]
    if change == "undelivered":
        args["delivered"] = set()
    elif change == "stale":
        args["records"] = {}
    elif change == "ungrounded":
        args["material"] = {}
    elif change == "empty_material":
        args["material"] = {"a": ()}
    elif change in {"unrelated", "hypothesis_refuted"}:
        relations = () if change == "unrelated" else (
            AssessmentHypothesisRelation(hypothesis_ref="h", relation="REFUTES", explanation="contradicts"),
        )
        args["records"] = {"a": record.model_copy(update={"proposal": record.proposal.model_copy(update={"hypothesis_relations": relations})})}
    elif change in {"refuted", "provisional"}:
        args["records"] = {"a": record.model_copy(update={"proposal": record.proposal.model_copy(update={"assessment": change.upper()})})}
    elif change == "conflict":
        args["selected"] = (hypothesis.model_copy(update={"conflicts": hypothesis.supports, "supports": ()}),)
    elif change == "wrong_hypothesis":
        args["bindings"] = {"v": {"other": ("fault", frozenset({"r1"}))}}
    elif change == "changed_mechanism":
        args["selected"] = (hypothesis.model_copy(update={"mechanism": "different"}),)
    elif change == "changed_target":
        args["selected"] = (hypothesis.model_copy(update={"fault_targets": ("r2",)}),)
    else:
        row = args["projected"].hypotheses[0]
        audit = HypothesisAssessmentAudit(revision=2, assessment="RETAINED", mechanism_changed=True)
        args["projected"] = EpistemicStateSummary(hypotheses=(row.model_copy(update={"audits": (audit,)}),))
    with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_ASSESSMENT_REQUIRED"):
        require_independent_assessments(**args)


def test_serialized_record_preserves_explicit_relation():
    args = sample()
    record = args["records"]["a"]
    args["records"] = {"a": AssessmentRecord.model_validate_json(record.model_dump_json())}
    require_independent_assessments(**args)


def test_nonsemantic_revision_remains_valid():
    args = sample()
    row = args["projected"].hypotheses[0]
    audit = HypothesisAssessmentAudit(revision=2, assessment="RETAINED")
    args["projected"] = EpistemicStateSummary(hypotheses=(row.model_copy(update={"audits": (audit,)}),))
    require_independent_assessments(**args)
