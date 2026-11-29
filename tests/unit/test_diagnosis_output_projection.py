"""Output projection preserves the authoritative result and honors the task format."""

import pytest

from anthill.case.presentation import render_diagnosis_result
from anthill.contracts.case import DiagnosisGoal, OutputSpec, TaskContract
from anthill.contracts.diagnosis import DiagnosisDecisionProposal, DiagnosisResult, FaultAnchor
from anthill.contracts.enums import DiagnosisDecision
from anthill.contracts.evidence import VersionAnchor


def fixture_result():
    anchor = FaultAnchor(
        hypothesis_ref="H", kind="CONFIGURATION", device="edge-b",
        subject_key="policy-7", evidence_ref="ev:1", contribution="filtering",
    )
    return DiagnosisResult(
        case_id="case:test", case_revision=1,
        proposal=DiagnosisDecisionProposal(
            decision=DiagnosisDecision.CONCLUDE, case_revision=0, scope_revision=0,
            evidence_version="v1", anchors=(anchor,),
        ),
        localization={"H": "policy-7"}, mechanisms={"H": "filtering"},
        fault_reasons={"H": "export-policy"}, supporting_findings=(),
        conflicting_findings=(), evidence_ids=("ev:1",), config_epoch="epoch:1",
        evidence_versions={"ev:1": VersionAnchor(
            config_epoch="epoch:1", observed_at="2026-01-01T00:00:00Z",
        )},
    )


def task(question):
    return TaskContract(
        question=question, goal=DiagnosisGoal.single_symptom("Destination unreachable"),
        readable_devices=frozenset({"edge-b"}),
    )


def spec():
    return OutputSpec(
        format="LINE_RECORDS", delimiter=";",
        fields=("fault-node", "destination-IP", "fault-reason"),
        allowed_fault_reasons=("import-policy", "export-policy"),
    )


def test_projection_uses_explicit_task_assignment_without_mutating_result():
    result = fixture_result()
    before = result.model_dump(mode="json")
    answer = render_diagnosis_result(
        result, spec(), task("Use topology names and 203.0.113.7 for destination-IP. "
                             "203.0.113.8 is reachable."),
    )
    assert answer == "edge-b;203.0.113.7;export-policy"
    assert result.model_dump(mode="json") == before
    assert result.proposal.anchors[0].destination is None
    assert result.evidence_ids == ("ev:1",)
    assert result.evidence_versions["ev:1"].config_epoch == "epoch:1"


@pytest.mark.parametrize("question", [
    "203.0.113.7 is unreachable and 203.0.113.8 is reachable.",
    "Use 203.0.113.7 for destination-IP. Use 203.0.113.8 for destination-IP.",
    "Use 999.0.0.1 for destination-IP.",
])
def test_missing_or_ambiguous_assignment_does_not_invent_record(question):
    answer = render_diagnosis_result(fixture_result(), spec(), task(question))
    assert answer.startswith("edge-b / policy-7")
    assert "Evidence IDs: ev:1" in answer


def test_projection_uses_agent_port_and_reason():
    result = fixture_result()
    anchor = result.proposal.anchors[0].model_copy(update={"fault_port": "Vlanif120"})
    result = result.model_copy(update={
        "proposal": result.proposal.model_copy(update={"anchors": (anchor,)}),
        "fault_reasons": {"H": "interface IP error"},
    })
    output = spec().model_copy(update={
        "allowed_fault_reasons": (),
        "alternate_field_sets": (("fault-node", "fault-port", "fault-reason"),),
    })
    assert render_diagnosis_result(result, output) == "edge-b;Vlanif120;interface IP error"


def test_anchor_destination_wins_and_disallowed_reason_is_not_rendered():
    result = fixture_result()
    anchor = result.proposal.anchors[0].model_copy(update={"destination": "192.0.2.9"})
    result = result.model_copy(update={
        "proposal": result.proposal.model_copy(update={"anchors": (anchor,)}),
    })
    question = task("Use 203.0.113.7 for destination-IP.")
    assert render_diagnosis_result(result, spec(), question) == "edge-b;192.0.2.9;export-policy"
    restricted = spec().model_copy(update={"allowed_fault_reasons": ("import-policy",)})
    assert render_diagnosis_result(result, restricted, question).startswith("edge-b / policy-7")
