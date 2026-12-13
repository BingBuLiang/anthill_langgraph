"""Synthetic independent assertion material through real archive, actor delivery and SQLite."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import OperationalError
from time import time
from uuid import uuid4

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.receipts import Receipt, retained_span_id
from anthill.host.budget import ACCESS_LIMITS
from anthill.host.dispatch import dispatch, start
from anthill.host.executor import runtime_hooks
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.network.capabilities import containerlab_capabilities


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
    root = "diagnosis.scoping"
    roles = AgentRoleRegistry.from_package()
    # This fixture exercises single SQLite actions, not the model I/O shell.
    hooks = runtime_hooks(
        roles=roles, capabilities=containerlab_capabilities(), epochs=epochs,
        read_gateway=None, allow_model_raw_output=True, store=store,
    )
    with store.transaction() as tx:
        tx.create(case)
        tx.create_scope(scope)
        owner = start(
            tx, case.case_id, root, roles, hooks["authorize"],
            {"deadline": time() + 30, "capacity": 3, "depth": 1, "max_handoffs": 0,
             "token_bound": 1000},
            {resource: quota * 20 if quota is not None else None
             for resource, quota in ACCESS_LIMITS.items()},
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
        raw = row.raw_output_refs[0]
        receipt = Receipt(
            case.case_id, row.observation_id, "stdout", 0, len(data), raw.digest,
            sha256(data).hexdigest(), raw, "MATCH", tuple(epochs.model_dump().values()),
            case.task.revision,
        )
        span = EvidenceSpan(
            span_id=retained_span_id(receipt), observation_id=row.observation_id, stream="stdout",
            start_byte=0, end_byte=len(data), blob_digest=raw.digest, slice_digest=receipt.slice_digest,
            retained_by=owner, receipt_id=f"fixture:{name}",
        )
        with store.transaction() as tx:
            tx.append_observation(row)
            tx.retain_span(case.case_id, span)
            tx.record(case.case_id, kind="material_delivered", actor=owner, turn=f"sample:{name}",
                      refs=[span.span_id])
        return span.span_id

    def submit(item, index=0, *, visible=None, material_cache=None, call_id="producer-1"):
        turn = uuid4().hex
        with store.transaction() as tx:
            workbench = hooks["project"](tx, case.case_id, owner, [])
            # Model transfer/confirmation is tested separately through the production SDK.
            tx.claim_turn(case.case_id, owner, turn)
            tx.record(case.case_id, kind="invoked", turn=turn, actor=owner,
                      selected=[], visible=[], basis=workbench["source_revision"])
            if visible:
                pins = [pin for pin in workbench["material_refs"] if pin.partition("@")[0] in visible]
                tx.record(case.case_id, kind="material_delivered", actor=owner, turn=turn, refs=pins)
            tx.save_reply(case.case_id, turn, {
                "role": "assistant", "tool_calls": [{"id": call_id, "type": "function", "function": {
                    "name": "assert_structure",
                    "arguments": json.dumps({"assertions": [{}] * index + [item]}),
                }}],
            })
            event = dispatch(tx, case.case_id, turn, 0, roles=roles, authorize=hooks["authorize"],
                             resolve=hooks["resolve"], tools=hooks["tools"])
            tx.end_turn(case.case_id, turn)
        assert event["outcome"] == "EXECUTED", event
        return event["result"]["assertions"][index]

    return store, case.case_id, deliver, submit


def graph(store, case_id):
    with store.transaction(write=False) as tx:
        return tx.topology(case_id)


def revision(store, case_id):
    with store.transaction(write=False) as tx:
        return tx.get(case_id).revision


def locator(device, kind, name):
    return f"{device} {kind} {name}"


def relation(left, right, refs):
    return {
        "subject": left, "target": right,
        "relation": "publishes_holdoff_events_to", "basis_refs": refs,
        "reason": "Source inventory names the sink, and sink inventory reports accepting these events.",
    }


def test_independent_new_endpoints_atomic_and_repeated_source_is_no_change(transaction):
    store, case_id, deliver, submit = transaction
    left = locator(A, "holdoff_publisher", "Fast-1")
    right = locator(B, "alarm_receiver", "Meter-7")
    left_ref = deliver("first", A, "Local holdoff publisher Fast-1 forwards events to alarm receiver Meter-7.\n")
    right_ref = deliver("second", B, "Local alarm receiver Meter-7 accepts holdoff publisher Fast-1.\n")
    initial = revision(store, case_id)
    cache = {}
    absent = submit(relation(left, right, [left_ref]), material_cache=cache)
    assert absent["outcome"] == "INSUFFICIENT_BASIS"
    assert revision(store, case_id) == initial and not graph(store, case_id).nodes

    item = relation(left, right, [left_ref, right_ref])
    result = submit(item, index=1, material_cache=cache)
    assert result["outcome"] == "WRITTEN"
    assert result["assurance"] == "GROUNDED_INTERPRETATION"
    assert result["basis_indices"] == [0, 1]
    assert set(result["changes"]) == {"STRUCTURE", "SOURCE"}

    with store.transaction(write=False) as tx:
        saved = tx.topology(case_id)
        [event] = [event for event in tx.diagnosis_events(case_id)
                   if event["kind"] == "action" and event["name"] == "assert_structure"
                   and event["result"]["assertions"][-1]["outcome"] == "WRITTEN"]
    assert len(saved.nodes) == 2 and revision(store, case_id) == initial
    [edge] = saved.edges.values()
    assert edge.relation_label == "open:publishes_holdoff_events_to"
    assert saved.nodes[edge.source].sources[0].refs == (left_ref,)
    assert saved.nodes[edge.target].sources[0].refs == (right_ref,)
    assert edge.sources[0].producer.index == 1 and event["ordinal"] == 0
    assert edge.sources[0].validation is None
    assert "reason" not in event and item["reason"] not in str(event)

    repeated = submit(item, index=2, visible=saved.nodes, material_cache=cache)
    assert repeated["outcome"] == "ALREADY_EXISTS"
    assert revision(store, case_id) == initial
    assert graph(store, case_id) == saved


def test_unseen_or_forged_ref_does_not_create_knowledge(transaction):
    store, case_id, deliver, submit = transaction
    left = locator(A, "holdoff_publisher", "Fast-1")
    right = locator(B, "alarm_receiver", "Meter-7")
    left_ref = deliver("first", A, "Local holdoff publisher Fast-1 forwards alarms.\n")
    initial = revision(store, case_id)
    assert submit(relation(left, right, [left_ref, "span:" + "a" * 64]))["outcome"] == "SOURCE_NOT_AUTHORIZED"
    assert not graph(store, case_id).nodes
    assert revision(store, case_id) == initial


def test_open_attribute_not_a_canonical_route_and_can_be_added_separately(transaction):
    store, case_id, deliver, submit = transaction
    name = locator(A, "holdoff_publisher", "Fast-1")
    basis = deliver("first", A, "Local holdoff publisher Fast-1 reports burst class limited.\n")
    item = {
        "subject": name, "basis_refs": [basis],
        "attributes": {"burst_class": "limited"}, "reason": "The report names this publisher and its burst class.",
    }
    result = submit(item)
    assert result["outcome"] == "WRITTEN"
    [node] = graph(store, case_id).nodes.values()
    assert node.attributes == {"open:burst_class": "limited"}
    assert node.attribute_sources["open:burst_class"][0].refs == (basis,)
    invalid = {**item, "attributes": {"custom_route": {"prefix": "0.0.0.0/0", "interface": "eth1"}}}
    rejection = submit(invalid, index=1, visible={node.id})
    assert rejection["code"] == "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY"
    assert graph(store, case_id).nodes[node.id] == node


def test_audit_write_failure_rolls_back_both_endpoints_edge_and_case(transaction, monkeypatch):
    store, case_id, deliver, submit = transaction
    left = locator(A, "holdoff_publisher", "Fast-1")
    right = locator(B, "alarm_receiver", "Meter-7")
    left_ref = deliver("first", A, "Local holdoff publisher Fast-1 reports events to Meter-7.\n")
    right_ref = deliver("second", B, "Local alarm receiver Meter-7 accepts events from Fast-1.\n")
    initial = revision(store, case_id)
    append = DomainTransaction.append_diagnosis_event

    def fail_audit(self, case_id, sequence, event):
        if event["kind"] == "action" and event["name"] == "assert_structure":
            raise OperationalError("synthetic audit write failure")
        return append(self, case_id, sequence, event)

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_audit)
    with pytest.raises(OperationalError, match="synthetic audit"):
        submit(relation(left, right, [left_ref, right_ref]))
    with store.transaction(write=False) as tx:
        assert tx.get(case_id).revision == initial
        saved = tx.topology(case_id)
        assert not saved.nodes and not saved.edges
        assert not any(row["kind"] == "action" and row["name"] == "assert_structure"
                       for row in tx.diagnosis_events(case_id))
    assert not graph(store, case_id).nodes


@pytest.mark.parametrize("key", ["state", "configured_priority", "reported_port_state"])
def test_existing_parser_vocabulary_does_not_downgrade_to_open(transaction, key):
    store, case_id, deliver, submit = transaction
    name = locator(A, "holdoff_publisher", "Fast-1")
    basis = deliver("first", A, "Local holdoff publisher Fast-1 reports state ready.\n")
    result = submit({
        "subject": name, "basis_refs": [basis],
        "attributes": {key: "ready"}, "reason": "The report names this publisher and its state.",
    })
    assert result["code"] == "STRUCTURAL_ATTRIBUTE_NOT_ESTABLISHED"
    assert not graph(store, case_id).nodes


@pytest.mark.parametrize("key", ["REPORTED_ROUTE", "observed_route"])
def test_actual_public_route_aliases_go_to_the_rule_not_open(transaction, key):
    store, case_id, deliver, submit = transaction
    basis = deliver("first", A, "Local config for interface eth1 with 192.0.2.1, not a RIB.\n")
    result = submit({
        "subject": locator(A, "interface", "eth1"), "basis_refs": [basis],
        "attributes": {key: {"prefix": "0.0.0.0/0", "interface": "eth1", "next_hop": "192.0.2.1"}},
    })
    assert result["code"] == "STRUCTURAL_RULE_NO_MATCH"
    assert not graph(store, case_id).nodes


def test_bare_subject_only_resolves_a_permitted_inventory_device(transaction):
    store, case_id, deliver, submit = transaction
    ref = deliver("local", A, "interface eth0 up")
    for subject in ("eth0", "UNKNOWN", "192.0.2.1", "EDGE_C"):
        assert submit({"subject": subject, "basis_refs": [ref]})["outcome"] == "AMBIGUOUS_SUBJECT"
    assert submit({"subject": B, "basis_refs": [ref]})["outcome"] == "INSUFFICIENT_BASIS"
    assert not graph(store, case_id).nodes
    assert submit({"subject": A, "basis_refs": [ref]})["outcome"] == "WRITTEN"
    [device] = graph(store, case_id).nodes.values()
    assert device.object.object_type == "DEVICE" and device.object.identity == {"device": A}
    assert submit({"subject": f"{A} interface eth0", "basis_refs": [ref]})["outcome"] == "WRITTEN"
    assert {n.object.object_type for n in graph(store, case_id).nodes.values()} == {"DEVICE", "INTERFACE"}


def test_two_word_locator_reuses_only_a_unique_visible_object(transaction):
    store, case_id, deliver, submit = transaction
    evidence = deliver("named", A, "Local interface eth0 and the holdoff publisher eth0 report ready.\n")
    named = {"subject": f"{A} eth0", "basis_refs": [evidence],
             "reason": "The source names this local object."}
    assert submit(named)["code"] == "STRUCTURAL_SUBJECT_UNRESOLVED"
    assert submit({**named, "subject": f"{A} interface eth0"}, index=1)["outcome"] == "WRITTEN"
    visible = set(graph(store, case_id).nodes)
    assert submit(named, index=2)["code"] == "STRUCTURAL_SUBJECT_UNRESOLVED"
    assert submit(named, index=3, visible=visible)["outcome"] == "ALREADY_EXISTS"
    opened = submit({**named, "subject": f"{A} holdoff_publisher eth0"}, call_id="producer-2")
    assert opened["outcome"] == "WRITTEN"
    previous = revision(store, case_id)
    ambiguous = submit(named, index=1, visible=graph(store, case_id).nodes, call_id="producer-2")
    assert ambiguous["code"] == "STRUCTURAL_SUBJECT_UNRESOLVED"
    assert revision(store, case_id) == previous
