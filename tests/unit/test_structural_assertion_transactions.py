"""Synthetic independent assertion material through real archive, actor delivery and SQLite."""

from datetime import UTC, datetime
from sqlite3 import OperationalError
from types import MethodType, SimpleNamespace

import pytest

from anthill.workbench import working_set
from anthill.host.budget import BudgetLedger
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import EvidenceAccess
from anthill.host.budget import ACCESS_LIMITS
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.case.orchestration.structural_assertions import commit_structural_assertion
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import CaseStatus
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.topology_update import validate_structural_assertion
from anthill.evidence.ledger import InMemoryEvidenceLedger


A, B = "EDGE_A", "EDGE_B"


@pytest.fixture
def transaction(tmp_path):
    case = CaseRecord(case_id="case:synthetic-assertions", task=TaskContract(
        question="Inspect synthetic service configuration", goal=DiagnosisGoal.single_symptom("unknown relation"),
        readable_devices={A, B}, allowed_operations={"READ_DEVICE_CONFIG"}, allowed_config_sections={"bgp"},
    ))
    scope = InvestigationScope(
        scope_id="scope:fixture", case_id=case.case_id, task_contract_revision=case.task.revision,
        observation_targets={A, B}, revision=0,
    )
    epochs = ContextEpochs(config_epoch="config:fixture", state_epoch="state:fixture")
    store = SQLiteDomainStore(tmp_path / "assertions.sqlite")
    active = case.advance(CaseStatus.RUNNING)
    with store.transaction() as tx:
        tx.create(case)
        tx.replace(active, case.revision)
        tx.create_scope(scope)
        graph = tx.topology(case.case_id)
    trace = DiagnosisTrace(case.case_id, store)
    session = SimpleNamespace(
        case=active, store=store, network_context=graph, scope=scope, epochs=epochs, trace=trace,
        inventory=SimpleNamespace(devices={A, B}), ledger=InMemoryEvidenceLedger(),
        committed_observations=[], allow_model_raw_output=True,
    )
    for check in ("require_current_model_context", "require_current_read_context"):
        setattr(session, check, MethodType(getattr(DiagnosisSession, check), session))
    access = EvidenceAccess(
        store=store, case=lambda: session.case, actor="diagnosis.scoping:fixture", allow_text=True,
        trace=trace, budget=BudgetLedger(dict(ACCESS_LIMITS)), epochs=epochs,
        remaining_seconds=lambda: 60, persist_budget=lambda _: None,
    )

    def deliver(name, device, content):
        data = content.encode()
        request = ReadRequest(case_id=case.case_id, request_id=name, device=device,
                              operation="READ_DEVICE_CONFIG", args={"section": "bgp"})
        row = ObservationRecord(
            case_id=case.case_id, observation_id="obs:" + name, request_id=request.request_id,
            device=device, operation=request.operation, request=request,
            collected_at=datetime.now(UTC), status="SUCCEEDED", raw_archive_status="AVAILABLE",
            payload=epochs.model_dump(), raw_output_refs=(RawOutputRef(
                stream="stdout", digest=store.raw_outputs(case.case_id).put(data),
                captured_bytes=len(data), capture_complete=True,
            ),),
        )
        with store.transaction() as tx:
            tx.append_observation(row)
        session.committed_observations.append(row)
        access.execute(EvidenceAction.model_validate({
            "operation": "restore", "observation_ids": [row.observation_id], "stream": "stdout",
        }))
        feedback = access.take_feedback()
        assert feedback is not None and feedback["status"] == "OK"
        windows = working_set.select_working_set(access, [feedback])
        invocation = f"fixture:{name}"
        access.dispatch_working_set(invocation, windows)
        access.confirm_working_set(invocation, windows)
        [window] = [window for window in windows if window['observation_id'] == row.observation_id]
        return "receipt:" + window["receipt_id"]

    def submit(item, index=0, *, visible=None, material_cache=None, call_id="producer-1"):
        return commit_structural_assertion(
            session, validate_structural_assertion(item), access=access, delivered_evidence=(),
            visible_refs=() if visible is None else visible, devices=frozenset({A, B}),
            permits=lambda row: row.device in {A, B}, delegation_id="fixture",
            invocation="fixture:assert", tool_call_id=call_id, item_index=index,
            material_cache={} if material_cache is None else material_cache,
        )

    return session, deliver, submit


def locator(device, kind, name):
    return f"{device} {kind} {name}"


def relation(left, right, refs):
    return {
        "subject": left, "target": right,
        "relation": "publishes_holdoff_events_to", "basis_refs": refs,
        "reason": "Source inventory names the sink, and sink inventory reports accepting these events.",
    }


def test_independent_new_endpoints_atomic_and_repeated_source_is_no_change(transaction):
    session, deliver, submit = transaction
    left = locator(A, "holdoff_publisher", "Fast-1")
    right = locator(B, "alarm_receiver", "Meter-7")
    left_ref = deliver("first", A, "Local holdoff publisher Fast-1 forwards events to alarm receiver Meter-7.\n")
    right_ref = deliver("second", B, "Local alarm receiver Meter-7 accepts holdoff publisher Fast-1.\n")
    initial = session.case.revision
    cache = {}
    absent = submit(relation(left, right, [left_ref]), material_cache=cache)
    assert absent["status"] == "INSUFFICIENT_BASIS"
    assert session.case.revision == initial and not session.network_context.nodes

    item = relation(left, right, [left_ref, right_ref])
    result = submit(item, index=1, material_cache=cache)
    assert result["status"] == "COMMITTED"
    assert result["assurance"] == "GROUNDED_INTERPRETATION"
    assert result["basis_indices"] == [0, 1]
    assert set(result["changes"]) == {"STRUCTURE", "SOURCE"}

    with session.store.transaction(write=False) as tx:
        saved = tx.topology(session.case.case_id)
        [event] = [event["payload"] for event in tx.diagnosis_events(session.case.case_id)
                   if event["kind"] == "scoping_structural_assertion_committed"]
    assert len(saved.nodes) == 2 and session.case.revision == initial + 1
    [edge] = saved.edges.values()
    assert edge.relation_label == "open:publishes_holdoff_events_to"
    assert saved.nodes[edge.source].sources[0].refs == (left_ref,)
    assert saved.nodes[edge.target].sources[0].refs == (right_ref,)
    assert edge.sources[0].producer.index == event["index"] == 1
    assert edge.sources[0].validation is None
    assert "reason" not in event and item["reason"] not in str(event)

    repeated = submit(item, index=2, visible=saved.nodes, material_cache=cache)
    assert repeated["status"] == "NO_CHANGE" and repeated["changed_refs"] == []
    assert session.case.revision == initial + 1
    assert session.network_context == saved


def test_unseen_or_forged_ref_does_not_create_knowledge(transaction):
    session, deliver, submit = transaction
    left = locator(A, "holdoff_publisher", "Fast-1")
    right = locator(B, "alarm_receiver", "Meter-7")
    left_ref = deliver("first", A, "Local holdoff publisher Fast-1 forwards alarms.\n")
    initial = session.case.revision
    assert submit(relation(left, right, [left_ref, "receipt:" + "a" * 64]))["status"] == "SOURCE_NOT_AUTHORIZED"
    assert not session.network_context.nodes
    assert session.case.revision == initial


def test_open_attribute_not_a_canonical_route_and_can_be_added_separately(transaction):
    session, deliver, submit = transaction
    name = locator(A, "holdoff_publisher", "Fast-1")
    basis = deliver("first", A, "Local holdoff publisher Fast-1 reports burst class limited.\n")
    item = {
        "subject": name, "basis_refs": [basis],
        "attributes": {"burst_class": "limited"}, "reason": "The report names this publisher and its burst class.",
    }
    result = submit(item)
    assert result["status"] == "COMMITTED"
    [node] = session.network_context.nodes.values()
    assert node.attributes == {"open:burst_class": "limited"}
    assert node.attribute_sources["open:burst_class"][0].refs == (basis,)
    invalid = {**item, "attributes": {"custom_route": {"prefix": "0.0.0.0/0", "interface": "eth1"}}}
    rejection = submit(invalid, index=1, visible={node.id})
    assert rejection["code"] == "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY"
    assert session.network_context.nodes[node.id] == node


def test_audit_write_failure_rolls_back_both_endpoints_edge_and_case(transaction, monkeypatch):
    session, deliver, submit = transaction
    left = locator(A, "holdoff_publisher", "Fast-1")
    right = locator(B, "alarm_receiver", "Meter-7")
    left_ref = deliver("first", A, "Local holdoff publisher Fast-1 reports events to Meter-7.\n")
    right_ref = deliver("second", B, "Local alarm receiver Meter-7 accepts events from Fast-1.\n")
    initial = session.case.revision
    append = DomainTransaction.append_diagnosis_event

    def fail_audit(self, case_id, sequence, event):
        if event["kind"] == "scoping_structural_assertion_committed":
            raise OperationalError("synthetic audit write failure")
        return append(self, case_id, sequence, event)

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_audit)
    with pytest.raises(OperationalError, match="synthetic audit"):
        submit(relation(left, right, [left_ref, right_ref]))
    with session.store.transaction(write=False) as tx:
        assert tx.get(session.case.case_id).revision == initial
        graph = tx.topology(session.case.case_id)
        assert not graph.nodes and not graph.edges
        assert not any(row["kind"] == "scoping_structural_assertion_committed"
                       for row in tx.diagnosis_events(session.case.case_id))
    assert not session.network_context.nodes


@pytest.mark.parametrize("key", ["state", "configured_priority", "reported_port_state"])
def test_existing_parser_vocabulary_does_not_downgrade_to_open(transaction, key):
    session, deliver, submit = transaction
    name = locator(A, "holdoff_publisher", "Fast-1")
    basis = deliver("first", A, "Local holdoff publisher Fast-1 reports state ready.\n")
    result = submit({
        "subject": name, "basis_refs": [basis],
        "attributes": {key: "ready"}, "reason": "The report names this publisher and its state.",
    })
    assert result["code"] == "STRUCTURAL_ATTRIBUTE_NOT_ESTABLISHED"
    assert not session.network_context.nodes


@pytest.mark.parametrize("key", ["REPORTED_ROUTE", "observed_route"])
def test_actual_public_route_aliases_go_to_the_rule_not_open(transaction, key):
    session, deliver, submit = transaction
    basis = deliver("first", A, "Local config for interface eth1 with 192.0.2.1, not a RIB.\n")
    result = submit({
        "subject": locator(A, "interface", "eth1"), "basis_refs": [basis],
        "attributes": {key: {"prefix": "0.0.0.0/0", "interface": "eth1", "next_hop": "192.0.2.1"}},
    })
    assert result["code"] == "STRUCTURAL_RULE_NO_MATCH"
    assert not session.network_context.nodes


def test_bare_subject_only_resolves_a_permitted_inventory_device(transaction):
    session, deliver, submit = transaction
    ref = deliver("local", A, "interface eth0 up")
    for subject in ("eth0", "UNKNOWN", "192.0.2.1", "EDGE_C"):
        assert submit({"subject": subject, "basis_refs": [ref]})["status"] == "AMBIGUOUS_SUBJECT"
    assert submit({"subject": B, "basis_refs": [ref]})["status"] == "INSUFFICIENT_BASIS"
    assert not session.network_context.nodes
    assert submit({"subject": A, "basis_refs": [ref]})["status"] == "COMMITTED"
    [device] = session.network_context.nodes.values()
    assert device.object.object_type == "DEVICE" and device.object.identity == {"device": A}
    assert submit({"subject": f"{A} interface eth0", "basis_refs": [ref]})["status"] == "COMMITTED"
    assert {n.object.object_type for n in session.network_context.nodes.values()} == {"DEVICE", "INTERFACE"}


def test_two_word_locator_reuses_only_a_unique_visible_object(transaction):
    session, deliver, submit = transaction
    evidence = deliver("named", A, "Local interface eth0 and the holdoff publisher eth0 report ready.\n")
    named = {"subject": f"{A} eth0", "basis_refs": [evidence],
             "reason": "The source names this local object."}
    assert submit(named)["code"] == "STRUCTURAL_SUBJECT_UNRESOLVED"
    assert submit({**named, "subject": f"{A} interface eth0"}, index=1)["status"] == "COMMITTED"
    visible = set(session.network_context.nodes)
    assert submit(named, index=2)["code"] == "STRUCTURAL_SUBJECT_UNRESOLVED"
    assert submit(named, index=3, visible=visible)["status"] == "NO_CHANGE"
    opened = submit({**named, "subject": f"{A} holdoff_publisher eth0"}, call_id="producer-2")
    assert opened["status"] == "COMMITTED"
    previous = session.case.revision
    ambiguous = submit(named, index=1, visible=session.network_context.nodes, call_id="producer-2")
    assert ambiguous["code"] == "STRUCTURAL_SUBJECT_UNRESOLVED"
    assert session.case.revision == previous
