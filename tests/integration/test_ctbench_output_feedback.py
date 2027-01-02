"""Exercise save_diagnosis output feedback with the verification boundary stubbed."""

import pytest

from anthill.agents.general_diagnosis.terminal import ConcludeAction
from anthill.case.records import CaseRecord, DiagnosisGoal, OutputSpec, TaskContract
from anthill.case.tools import DiagnosisCapability, SaveDiagnosisTool, reject_result
from anthill.contracts.references import ReferenceIssue
from anthill.ctbench.output import scoring_line, validate_outputs
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import READ_CLI

OSPF = "OSPF configuration error"
SPEC = OutputSpec(format="LINE_RECORDS", fields=("fault-node", "destination-IP", "fault-reason"),
                  adapter_options={"destination-IP": (OSPF, "route"), "fault-port": (OSPF, "shutdown")})


@pytest.fixture
def context(tmp_path):
    def propose(tx, case_id, actor, action, *, check_output, topology_basis):
        # A write before validation must roll back on any failed row.
        tx.record(case_id, kind="result_proposed", actor=actor, ref="R1", proposal=action.model_dump(mode="json", exclude_unset=True))
        try:
            check_output(action.locations, action.output_selections, SPEC)
        except ReferenceIssue as error:
            reject_result(error, error.field, None, action, {}, (), None)
        return "R1"

    task = TaskContract(question="Diagnose OSPF.", output_spec=SPEC, goal=DiagnosisGoal.single_symptom("Ping fails."),
                        readable_devices=frozenset({"Leaf1", "Leaf2"}), allowed_operations=frozenset({READ_CLI}))
    with SQLiteDomainStore(tmp_path / "case.db").transaction() as tx:
        tx.create(CaseRecord(case_id="case:test", task=task))
        yield DiagnosisCapability(tx, "case:test", "A2", None, validate_outputs, propose)


def save(context, *rows):
    locations = [
        dict(device=f"Leaf{i}", object="OSPF", fault_kind="INCORRECT", sources=[f"E{i}"],
             **({"outputs": outputs} if outputs else {}))
        for i, outputs in enumerate(rows, 1)
    ]
    return SaveDiagnosisTool().execute(dict(kind="CONCLUDE", hypothesis="hyp:test@1",
                                            summary="Network type mismatch.", locations=locations), context)


def test_missing_outputs_retry_preserves_both_devices(context):
    failed = save(context, [], [])
    assert failed["status"] == "FAILED"
    assert not context.tx.diagnosis_events(context.case_id)
    for i in range(2):
        assert f"locations[{i}].outputs" in str(failed["errors"])
        assert f"Leaf{i+1}" in str(failed["errors"])
    assert "fault_reason" in str(failed["errors"])
    row = {"fault_reason": OSPF, "fault_port": "GE1/0/2"}
    assert save(context, [row], [row])["status"] == "SAVED"
    event, = context.tx.diagnosis_events(context.case_id)
    action = ConcludeAction.model_validate(event["proposal"])
    assert [
        scoring_line(action.locations[item.location_index], item, SPEC, f"output_selections[{i}]")
        for i, item in enumerate(action.output_selections)
    ] == [f"Leaf1;GE1/0/2;{OSPF}", f"Leaf2;GE1/0/2;{OSPF}"]


def test_independent_errors_across_locations_and_rows(context):
    failed = save(context, [
        dict(fault_reason="route", destination="10.0.0.1/24"),
        dict(fault_reason=OSPF, destination="10.0.0.1", fault_port="GE1/0/3"),
    ], [dict(fault_reason="shutdown", fault_port="GE1/0/0,GE1/0/1"), dict(fault_reason="unknown")])
    assert failed["status"] == "FAILED"
    assert not context.tx.diagnosis_events(context.case_id)
    errors = {e["path"]: e["message"] for e in failed["errors"]}
    assert len(errors) == len(failed["errors"]) == 5
    assert "prefix length" in errors["locations[0].outputs[0].destination"]
    assert "fault_port" in errors["locations[0].outputs[1].destination"]
    assert "destination" in errors["locations[0].outputs[1].fault_port"]
    assert "single" in errors["locations[1].outputs[0].fault_port"]
    assert OSPF in errors["locations[1].outputs[1].fault_reason"]


@pytest.mark.parametrize("reason, suffix", [(OSPF, ""), ("route", ".destination"), ("shutdown", ".fault_port")])
def test_missing_locator_on_second_location(context, reason, suffix):
    issue, = save(context, [], [dict(fault_reason=reason)])["errors"]
    assert issue["path"] == "locations[1].outputs[0]" + suffix
    if not suffix:
        assert "exactly one" in issue["message"]
    assert save(context, [], [dict(fault_reason=OSPF, destination="10.0.0.1")])["status"] == "SAVED"


def test_unknown_reason_still_checks_format_without_guessing_required_locator(context):
    errors = save(context, [dict(fault_reason="unknown", destination="bad")])["errors"]
    assert [e["path"] for e in errors] == [
        "locations[0].outputs[0].fault_reason", "locations[0].outputs[0].destination",
    ]


def test_wrong_locator_identifies_both_removal_and_required_field(context):
    errors = save(context, [dict(fault_reason="route", fault_port="GE1/0/1")])["errors"]
    assert [e["path"] for e in errors] == [
        "locations[0].outputs[0].fault_port", "locations[0].outputs[0].destination",
    ]
