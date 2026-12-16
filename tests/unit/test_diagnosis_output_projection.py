"""Output formatting uses submitted choices and never infers diagnosis fields."""

import pytest

from anthill.case.records import OutputSpec
from anthill.case.result import (
    DiagnosisDecision,
    DiagnosisResult,
    FaultLocation,
    RCAResult,
    ResultBasisBinding,
    SourceBinding,
    TaskOutputSelection,
)
from anthill.contracts.references import ReferenceIssue
from anthill.ctbench.output import scoring_line
from anthill.entrypoints.presentation import render_diagnosis_result
from anthill.evidence.observations import VersionAnchor
from anthill.evidence.pool import EvidenceSpan


def fixture_result(selections=()):
    version = VersionAnchor(config_epoch="epoch:1", observed_at="2026-01-01T00:00:00Z")
    locations = (
        FaultLocation(device="edge-b", object="policy attached to Transit 北", fault_kind="INCORRECT",
                      references=("E1",)),
        FaultLocation(object="related evidence locus", fault_kind="OPERATIONAL", references=("E2",)),
    )
    return DiagnosisResult(
        case_id="case:test", case_revision=1,
        results=(RCAResult(result_id="R1", decision=DiagnosisDecision.CONCLUDE,
                           summary="Filtering", locations=locations, basis_bindings=tuple(
                               ResultBasisBinding(reference=ref, source_refs=(ref,)) for ref in ("E1", "E2")),
                           output_selections=selections, mechanisms={"H": "filtering"}),),
        config_epoch="epoch:1",
        source_bindings={ref: SourceBinding(
            operation="READ_CLI", version=version,
            span=EvidenceSpan(span_id=ref, observation_id="O1", stream="stdout",
                device="fixture", command="display", origin="UNKNOWN",
                captured_bytes=2, capture_complete=True, truncated=False,
                coverage={"domain": "fixture"}, version=version,
                initiator=None, executor=None,
                start_byte=i, end_byte=i+1, blob_digest="a"*64, slice_digest="b"*64))
            for i, ref in enumerate(("E1", "E2"))},
    )


def spec(*, closed=True):
    return OutputSpec(
        format="LINE_RECORDS", delimiter=";",
        fields=("fault-node", "destination-IP", "fault-reason"),
        alternate_field_sets=(("fault-node", "fault-port", "fault-reason"),),
        one_fault_per_line=True,
        allowed_fault_reasons=("export-policy", "interface IP error"),
        adapter_options=({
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
    assert "edge-b / policy attached to Transit 北" in text and "Evidence IDs: E1, E2" in text
    assert "edge-b;" not in text


@pytest.mark.parametrize("device", [None, "bad device", "bad;device"])
def test_benchmark_location_requires_a_usable_explicit_or_resolved_device(device):
    location = FaultLocation(device=device, object="not a command", fault_kind="MISSING",
                             references=("E1",))
    row = TaskOutputSelection(location_index=0, destination="203.0.113.7", fault_reason="export-policy")
    with pytest.raises(ReferenceIssue, match="CTBENCH_ANSWER_FIELDS") as rejected:
        scoring_line(location, row, spec(), "output_selections[0]")
    assert rejected.value.field.endswith(".location_index")


def test_human_display_keeps_multiple_locations_and_references_without_task_choices():
    text = render_diagnosis_result(fixture_result(), None)
    assert "Mechanism H (locations 1, 2): filtering" in text
    assert "Location 1 [INCORRECT]: edge-b / policy attached to Transit 北" in text
    assert "Location 2 [OPERATIONAL]: related evidence locus" in text
    assert "References: E1" in text and "References: E2" in text


def test_benchmark_does_not_manufacture_rows_when_no_selection_was_committed():
    with pytest.raises(ValueError, match="no CTBench output selections"):
        render_diagnosis_result(fixture_result(), spec())


def test_two_results_keep_local_output_indexes_and_distinct_devices():
    first = fixture_result((TaskOutputSelection(
        location_index=0, destination="203.0.113.7", fault_reason="export-policy",
    ),))
    row, = first.results
    second = row.model_copy(update={
        "result_id": "R2", "mechanisms": {"hyp:second@1": "Interface address mismatch"},
        "locations": (row.locations[0].model_copy(update={"device": "edge-c"}),),
        "output_selections": (TaskOutputSelection(
            location_index=0, fault_port="GE0/2", fault_reason="interface IP error",
        ),),
    })
    result = first.model_copy(update={"results": (row, second)})
    assert render_diagnosis_result(result, spec()).splitlines() == [
        "edge-b;203.0.113.7;export-policy", "edge-c;GE0/2;interface IP error",
    ]
    assert [item.output_selections[0].location_index for item in result.results] == [0, 0]
