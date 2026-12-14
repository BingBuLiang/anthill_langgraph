"""Output formatting uses submitted choices and never infers diagnosis fields."""

import pytest

from anthill.case.diagnosis import DiagnosisResult
from anthill.case.records import OutputSpec
from anthill.case.result_contract import (
    DiagnosisDecision, DiagnosisDecisionProposal, FaultLocation, TaskOutputSelection,
)
from anthill.ctbench.output import scoring_line
from anthill.entrypoints.presentation import render_diagnosis_result
from anthill.evidence.records import VersionAnchor
from anthill.evidence.references import ReferenceIssue


def fixture_result(selections=()):
    locations = (
        FaultLocation(device="edge-b", object="policy attached to Transit 北", fault_kind="INCORRECT",
                      references=("ev:1",)),
        FaultLocation(object="related evidence locus", fault_kind="OPERATIONAL", references=("ev:2",)),
    )
    return DiagnosisResult(
        case_id="case:test", case_revision=1,
        proposal=DiagnosisDecisionProposal(
            decision=DiagnosisDecision.CONCLUDE, case_revision=0,
            evidence_version="v1", locations=locations, output_selections=selections,
            locations_by_target={"H": (0, 1)},
        ),
        mechanisms={"H": "filtering"},
        evidence_ids=("ev:1", "ev:2"), config_epoch="epoch:1",
        evidence_versions={"ev:1": VersionAnchor(
            config_epoch="epoch:1", observed_at="2026-01-01T00:00:00Z",
        )},
    )


def spec(*, closed=True):
    return OutputSpec(
        format="LINE_RECORDS", delimiter=";",
        fields=("fault-node", "destination-IP", "fault-reason"),
        alternate_field_sets=(("fault-node", "fault-port", "fault-reason"),),
        one_fault_per_line=True,
        allowed_fault_reasons=("export-policy", "interface IP error"),
        fault_reasons_by_locator=({
            "destination-IP": ("export-policy",), "fault-port": ("interface IP error",),
        } if closed else {}),
    )


def test_multiple_explicit_scoring_rows_per_location_preserve_order_and_result():
    result = fixture_result((
        TaskOutputSelection(location_index=0, fault_port="Vlanif120", fault_reason="interface IP error"),
        TaskOutputSelection(location_index=0, destination="203.0.113.8", fault_reason="export-policy"),
        TaskOutputSelection(location_index=0, destination="203.0.113.7", fault_reason="export-policy"),
    ))
    before = result.model_dump(mode="json")
    assert render_diagnosis_result(result, spec()) == (
        "edge-b;Vlanif120;interface IP error\n"
        "edge-b;203.0.113.8;export-policy\n"
        "edge-b;203.0.113.7;export-policy"
    )
    assert result.model_dump(mode="json") == before
    assert "related evidence locus" in render_diagnosis_result(result, None)


def test_non_benchmark_output_uses_explicit_values_only():
    result = fixture_result((TaskOutputSelection(
        location_index=0, destination="192.0.2.9", fault_reason="export-policy",
    ),))
    assert render_diagnosis_result(result, spec(closed=False)) == "edge-b;192.0.2.9;export-policy"
    missing = fixture_result((TaskOutputSelection(location_index=0, fault_reason="export-policy"),))
    text = render_diagnosis_result(missing, spec(closed=False))
    assert "edge-b / policy attached to Transit 北" in text and "Evidence IDs: ev:1, ev:2" in text
    assert "edge-b;" not in text


@pytest.mark.parametrize("device", [None, "bad device", "bad;device"])
def test_benchmark_location_requires_a_usable_explicit_or_resolved_device(device):
    location = FaultLocation(device=device, object="not a command", fault_kind="MISSING",
                             references=("ev:1",))
    row = TaskOutputSelection(location_index=0, destination="203.0.113.7", fault_reason="export-policy")
    with pytest.raises(ReferenceIssue, match="CTBENCH_ANSWER_FIELDS") as rejected:
        scoring_line(location, row, spec(), "selected[0].output_selections[0]")
    assert rejected.value.field.endswith(".location_index")


def test_human_display_keeps_multiple_locations_and_references_without_task_choices():
    text = render_diagnosis_result(fixture_result(), None)
    assert "Mechanism H (locations 1, 2): filtering" in text
    assert "Location 1 [INCORRECT]: edge-b / policy attached to Transit 北" in text
    assert "Location 2 [OPERATIONAL]: related evidence locus" in text
    assert "References: ev:1" in text and "References: ev:2" in text


def test_benchmark_does_not_manufacture_rows_when_no_selection_was_committed():
    with pytest.raises(ValueError, match="no CTBench output selections"):
        render_diagnosis_result(fixture_result(), spec())
