"""The simplified wire must reduce to the original, independently admitted actions."""

import json

import pytest
from pydantic import TypeAdapter, ValidationError

from anthill.agents.general_diagnosis.terminal import ConcludeAction, TerminalAction
from anthill.case.records import OutputSpec
from anthill.contracts.references import ReferenceIssue
from anthill.ctbench.output import scoring_line
from anthill.host.validation import compact_schema
from anthill.host.validation import validation_detail
from anthill.reasoning.result_proposals import Finish, SaveDiagnosis, result_field

_LOCATION = {"object": "route", "fault_kind": "MISSING", "sources": ["E1"]}
_RCA = {
    "hypothesis": "hyp:a@2",
    "summary": "No route.",
    "locations": [_LOCATION],
    "explains": [{"symptom": "S1", "reason": "The next hop cannot be reached."}],
}
_PARTIAL = {"kind": "PARTIAL", "summary": "Affected segment.", "unresolved": ["Cause unknown."]}
_ABSTAIN = {"kind": "ABSTAIN", "reason": "Not enough evidence."}
_TERMINAL = TypeAdapter(TerminalAction)


@pytest.mark.parametrize("device, kind, key, required", [
    ("FW_01", "MISSING", "device", "configuration evidence"),
    ("Core_SW", "MISSING", "sources", "configuration evidence"),
    ("Core_SW", "OPERATIONAL", "sources", "observed state"),
])
def test_save_diagnosis_location_feedback(monkeypatch, device, kind, key, required):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from anthill.case import provenance
    from anthill.case.tools import SaveDiagnosisTool, reject_result, submit_result

    observation = SimpleNamespace(device="Core_SW", status="SUCCEEDED", origin=None)
    leaf = SimpleNamespace(span=SimpleNamespace(span_id="E1"))
    monkeypatch.setattr(provenance, "bind_decision_basis", lambda *a, **kw: ((), ()))
    monkeypatch.setattr(provenance, "Citation", lambda *args: SimpleNamespace(sources=(leaf,)))
    monkeypatch.setattr(provenance, "is_configuration_source", lambda obs: kind == "OPERATIONAL")
    _, locate = provenance.response_sources(Mock(), "case", "A2", None, None,
                                            validation=lambda ref: (observation, None))

    def propose(tx, case_id, actor, action, **kwargs):
        try:
            locate(action.locations[0], "locations[0]")
        except ReferenceIssue as error:
            reject_result(error, error.field, None, action, {}, (), None)

    def save(action):
        return submit_result(None, "case", "A2", action, snapshot=None, check_output=None, propose_result=propose)

    feedback = SaveDiagnosisTool().execute({
        "kind": "CONCLUDE", "hypothesis": "hyp:test@1", "summary": "Policy failure.",
        "locations": [dict(_LOCATION, device=device, fault_kind=kind)],
    }, SimpleNamespace(save=save))
    assert feedback["status"] == "FAILED"
    assert len(feedback["errors"]) == 1, feedback
    [issue] = feedback["errors"]
    assert issue["path"] == f"locations[0].{key}"
    assert "finish_diagnosis" not in issue["message"]
    for part in (device, "Core_SW", kind, "locations[0].sources", required):
        assert part in issue["message"]


def test_save_diagnosis_public_examples():
    from types import SimpleNamespace

    from anthill.host.executor import runtime_hooks

    hooks = runtime_hooks(roles=SimpleNamespace(ids=lambda: ()), read_gateway=None)
    tool = hooks["tools"]["save_diagnosis"][0]["function"]
    examples = [json.loads(line) for line in tool["description"].splitlines() if line.startswith("{")]
    assert sorted(row["kind"] for row in examples) == ["ABSTAIN", "CONCLUDE", "PARTIAL"]
    for row in examples:
        SaveDiagnosis.model_validate(row)
    assert all(field["description"] for field in tool["parameters"]["properties"].values())


def test_wire_uses_one_public_object_and_no_internal_fields():
    schema = compact_schema(SaveDiagnosis.model_json_schema())
    assert schema["type"] == "object" and "anyOf" not in schema and "oneOf" not in schema
    assert schema["then"]["required"] == ["hypothesis", "summary", "locations", "explains"]
    for name in (
        "location_index",
        "case_revision",
        "evidence_version",
        "output_selections",
        "basis",
        "references",
        "explained_symptoms",
        "explanation",
        "alternative_hypotheses",
    ):
        assert f'"{name}"' not in json.dumps(schema)
    assert set(Finish.model_json_schema()["properties"]) == {"results", "note"}
    assert Finish.model_json_schema()["required"] == ["results"]


def test_single_rca_preserves_unbound_device_and_report_and_all_optional_grounds():
    optional = {
        "relation_refs": ["rel:1"],
        "decisive_counterevidence": True,
        "limitations": ["Only one snapshot."],
        "unresolved": ["Underlying cause."],
    }
    action = SaveDiagnosis.model_validate({**_RCA, **optional, "sources": ["claim:c@1"]}).terminal()
    assert action == _TERMINAL.validate_python(
        {
            "kind": "CONCLUDE",
            "hypothesis": "hyp:a@2",
            "summary": "No route.",
            "locations": [{"object": "route", "fault_kind": "MISSING", "references": ["E1"]}],
            "explained_symptoms": [
                {"symptom": "S1", "explanation": "The next hop cannot be reached."}
            ],
            "basis": ["claim:c@1"],
            **optional,
        }
    )
    assert isinstance(action, ConcludeAction) and action.locations[0].device is None
    assert action.reports == action.output_selections == ()


_SPEC = OutputSpec(
    format="LINE_RECORDS",
    fields=("fault-node", "destination-IP", "fault-reason"),
    alternate_field_sets=(("fault-node", "fault-port", "fault-reason"),),
    adapter_options={"destination-IP": ("route",), "fault-port": ("port",)},
)


def test_multi_location_rows_and_existing_score_format_are_unchanged():
    rows = [
        {"destination": "192.0.2.1", "fault_reason": "route"},
        {"destination": "192.0.2.2", "fault_reason": "route"},
        {"fault_port": "GE0/0/1", "fault_reason": "port"},
    ]
    public = {
        **_RCA,
        "kind": "CONCLUDE",
        "reports": ["m:1"],
        "locations": [
            {**_LOCATION, "device": "R1", "outputs": rows[:2]},
            {**_LOCATION, "device": "R2"},
            {
                "device": "R3",
                "object": "port",
                "fault_kind": "INCORRECT",
                "sources": ["E2"],
                "outputs": rows[2:],
            },
        ],
    }
    proposal = SaveDiagnosis.model_validate(public)
    action = proposal.terminal()
    assert isinstance(action, ConcludeAction)
    expected = _TERMINAL.validate_python(
        {
            "kind": "CONCLUDE",
            "hypothesis": "hyp:a@2",
            "summary": "No route.",
            "reports": ["m:1"],
            "locations": [
                {
                    "device": "R1",
                    "object": "route",
                    "fault_kind": "MISSING",
                    "references": ["E1"],
                },
                {
                    "device": "R2",
                    "object": "route",
                    "fault_kind": "MISSING",
                    "references": ["E1"],
                },
                {
                    "device": "R3",
                    "object": "port",
                    "fault_kind": "INCORRECT",
                    "references": ["E2"],
                },
            ],
            "output_selections": [
                {**rows[0], "location_index": 0},
                {**rows[1], "location_index": 0},
                {**rows[2], "location_index": 2},
            ],
            "explained_symptoms": [
                {"symptom": "S1", "explanation": "The next hop cannot be reached."}
            ],
        }
    )
    assert action == expected
    assert [
        scoring_line(action.locations[row.location_index], row, _SPEC, f"output_selections[{i}]")
        for i, row in enumerate(action.output_selections)
    ] == ["R1;192.0.2.1;route", "R1;192.0.2.2;route", "R3;GE0/0/1;port"]
    for source in (public, proposal, action, action.model_dump(mode="json")):
        assert (
            result_field("output_selections[1].destination", source)
            == "locations[0].outputs[1].destination"
        )
        assert (
            result_field("output_selections[2].fault_port", source)
            == "locations[2].outputs[0].fault_port"
        )
        assert result_field("output_selections[2].location_index", source) == "locations[2].device"


@pytest.mark.parametrize(
    ("row", "key"),
    [
        ({"fault_reason": "route"}, "destination"),
        ({"fault_reason": "port"}, "fault_port"),
        ({"fault_reason": "unknown"}, "fault_reason"),
        ({"destination": "192.0.2.1"}, "fault_reason"),
    ],
)
def test_ctbench_rejects_invalid_row_at_the_submitted_location(row, key):
    public = {**_RCA, "locations": [_LOCATION, {**_LOCATION, "device": "R1", "outputs": [row]}]}
    action = SaveDiagnosis.model_validate(public).terminal()
    assert isinstance(action, ConcludeAction)
    with pytest.raises(ReferenceIssue) as exc:
        scoring_line(
            action.locations[1], action.output_selections[0], _SPEC, "output_selections[0]"
        )
    assert exc.value.code == "CTBENCH_ANSWER_FIELDS"
    assert result_field(exc.value.field, public) == f"locations[1].outputs[0].{key}"


def test_partial_and_abstain_preserve_existing_semantics():
    extra = {"limitations": ["Limited scope."], "follow_up": "Collect another sample."}
    partial = {**_PARTIAL, **extra, "hypotheses": ["hyp:a@2"], "reports": {"hyp:a@2": ["m:3"]}}
    actual = SaveDiagnosis.model_validate({**partial, "sources": ["E1"]}).terminal()
    assert actual == _TERMINAL.validate_python({**partial, "basis": ["E1"]})
    abstain = {**_ABSTAIN, **extra, "unresolved": ["Routing state."]}
    assert SaveDiagnosis.model_validate(abstain).terminal() == _TERMINAL.validate_python(abstain)


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({**_RCA, "reason": "Stop."}, "reason"),
        ({**_RCA, "hypotheses": []}, "hypotheses"),
        ({**_RCA, "follow_up": None}, "follow_up"),
        ({**_PARTIAL, "locations": []}, "locations"),
        ({**_PARTIAL, "hypothesis": "hyp:a@2"}, "hypothesis"),
        ({**_ABSTAIN, "reports": {}}, "reports"),
        ({**_ABSTAIN, "sources": []}, "sources"),
        ({**_ABSTAIN, "decisive_counterevidence": False}, "decisive_counterevidence"),
    ],
)
def test_no_silent_discard_of_inapplicable_fields(payload, field):
    with pytest.raises(ValidationError) as exc:
        SaveDiagnosis.model_validate(payload)
    assert [(e["type"], e["loc"]) for e in exc.value.errors()] == [
        ("diagnosis_inapplicable_field", (field,))
    ]


@pytest.mark.parametrize(
    ("patch", "path"),
    [
        ({"hypothesis": None}, "hypothesis"),
        ({"summary": "x" * 1601}, "summary"),
        ({"reports": []}, "reports"),
        ({"reports": ["bad"]}, "reports[0]"),
        ({"reports": {"hyp:a@2": ["m:1"]}}, "reports"),
        ({"locations": [{**_LOCATION, "sources": ["obs:a"]}]}, "locations[0].sources[0]"),
        (
            {"locations": [{**_LOCATION, "outputs": [{"location_index": 0}]}]},
            "locations[0].outputs[0].location_index",
        ),
        ({"locations": [{**_LOCATION, "outputs": [{}] * 33}] * 2}, "locations"),
        ({"explains": [{"symptom": "S1"}]}, "explains[0].reason"),
        ({"case_revision": 9}, "case_revision"),
        ({"output_selections": []}, "output_selections"),
    ],
)
def test_errors_refer_to_public_input_without_union_noise(patch, path):
    with pytest.raises(ValidationError) as exc:
        SaveDiagnosis.model_validate({**_RCA, **patch})
    details = validation_detail(exc.value, SaveDiagnosis.model_json_schema())
    assert [issue["field_path"] for issue in details] == [path]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"kind": "UNKNOWN"},
        {"kind": "PARTIAL", "summary": "X"},
        {**_PARTIAL, "reports": ["m:1"]},
        {"kind": "ABSTAIN"},
        {**_ABSTAIN, "unresolved": ["x"] * 9},
    ],
)
def test_missing_or_invalid_branch_requirements_are_rejected(payload):
    with pytest.raises(ValidationError):
        SaveDiagnosis.model_validate(payload)


def test_finish_maps_only_explicit_selections_and_never_infers_a_result():
    selected = ["R2", "R1"]
    assert Finish.model_validate({"results": selected}).internal() == {
        "references": selected,
        "content": "Finish with the selected Results.",
    }
    assert Finish.model_validate({"results": selected, "note": "Done."}).internal() == {
        "references": selected,
        "content": "Done.",
    }
    for args in (
        {},
        {"results": []},
        {"results": ["hyp:x@1"]},
        {"references": selected},
        {"results": selected, "content": "old"},
        {"results": selected, "note": " "},
    ):
        with pytest.raises(ValidationError):
            Finish.model_validate(args, strict=True)
    assert result_field("references[1]") == "results[1]"
    assert result_field("content") == "note"
    assert result_field("basis[1]") == "sources[1]"
    assert result_field("locations[2].references[1]") == "locations[2].sources[1]"
    assert result_field("explained_symptoms[1].explanation") == "explains[1].reason"
    assert result_field("explained_symptoms[1].symptom") == "explains[1].symptom"
