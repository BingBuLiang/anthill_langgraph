"""P2 continuity and isolation through the real Mock SDK/SQLite entry point."""

from native_tool_fixture import stored_material
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from hashlib import sha256

import test_runtime_p01 as runtime_fixture
from test_p3_s5_verification import claim, working_windows
from test_r1_multihop_integration import (
    COMMAND, SEED, TRANSIT, _checked_wire, _environment, _observe,
)
from test_runtime_p01 import completion, events, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.orchestration.read_coordinator import DiagnosisReadCoordinator
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
from anthill.infrastructure.agent_backends import model_debug, structured_openai


ABSTAIN = {"decision": "abstain", "summary": "The available facts do not establish the cause."}
SEED_RAW = "P2 table entry: route is present locally.\n"
GDA_EARLY = "The table contains a local route; whether the peer filters it remains an open candidate."


def reply_with_prose(prose, *actions):
    response = tools_reply(*actions[0], *actions[1:])
    content = response.json()
    message = content["choices"][0]["message"]
    message["content"] = prose
    return completion(calls=message["tool_calls"], choices=content["choices"])


def native_units(messages):
    """Read the actual ordered provider input, not an internally assembled payload."""
    units = []
    consumed = set()
    for index, row in enumerate(messages):
        if row["role"] != "assistant" or not row.get("tool_calls"):
            continue
        ids = [item["id"] for item in row["tool_calls"]]
        assert len(set(ids)) == len(ids)
        tools = messages[index + 1:index + 1 + len(ids)]
        assert [item["role"] for item in tools] == ["tool"] * len(ids)
        assert [item["tool_call_id"] for item in tools] == ids
        consumed.update(range(index + 1, index + 1 + len(ids)))
        units.append((row, [json.loads(item["content"]) for item in tools]))
    assert consumed == {i for i, message in enumerate(messages) if message["role"] == "tool"}
    return units


def calls_of(message):
    return [(item["function"]["name"], json.loads(item["function"]["arguments"]))
            for item in message["tool_calls"]]


def search(observation_id, text):
    return ("look", {"request": {
        "operation": "search", "observation_ids": [observation_id],
        "stream": "stdout", "query": text,
    }})


def records_on_disk(db):
    root = db.with_name(db.name + ".model_debug")
    for path in sorted(root.rglob("*.jsonl")):
        for line in path.read_bytes().splitlines(keepends=True):
            yield path, line, json.loads(line)


def _user_field(messages, payload, field):
    if field in payload:
        return payload[field]
    for message in messages:
        if message["role"] == "user" and message["content"].lstrip().startswith("{"):
            data = json.loads(message["content"])
            if field in data:
                return data[field]
    raise AssertionError(f"Missing {field} in actual SDK user input")


def _verify_private_frame(db, event):
    root = db.with_name(db.name + ".model_debug")
    record = event["record"]
    path = root / record["ref"]
    offset, size = record["record_offset"], record["record_bytes"]
    frame = path.read_bytes()[offset:offset + size]
    assert len(frame) == size and frame.endswith(b"\n")
    assert sha256(frame).hexdigest() == record["record_sha256"]
    return json.loads(frame)


async def test_gda_early_prose_calls_and_mixed_results_stay_native_without_redelivery(tmp_path, monkeypatch):
    devices = (SEED, *TRANSIT, "TRANSIT_C", "TRANSIT_D")
    captures = {SEED: SEED_RAW, **{
        device: f"P2 authorized capture for {device}: link is present.\n" for device in devices[1:]
    }}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    requests = []
    source = {}
    outcome = {}

    def provider(messages, payload):
        requests.append((messages, payload))
        turn = len(requests)
        if turn == 1:
            return reply_with_prose("Begin with the local table.", _observe(SEED))
        if turn == 2:
            [window] = material_ranges(payload)
            source["id"] = window["ref"]
            outcome["query_calls"] = (
                search(source["id"], "route is present"),
                search(source["id"], "route is absent"),
            )
            return reply_with_prose(GDA_EARLY, *outcome["query_calls"])
        if turn == 3:
            return reply_with_prose(
                "Compare a legal view and an unavailable target.",
                _observe(devices[1]), _observe("UNAVAILABLE_P2_TARGET"),
            )
        if turn in {4, 5, 6}:
            return reply_with_prose(
                f"Check independent local evidence at step {turn}.",
                _observe(devices[turn - 2]),
            )
        assert turn == 7
        return reply_with_prose("The candidate is not proven.", ("respond", ABSTAIN))

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=devices, operations={READ_CLI}, first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert len(requests) == 7

    early_units = native_units(requests[2][0])
    late_messages, late_payload = requests[6]
    late_units = native_units(late_messages)
    assert "recent_interactions" not in late_payload
    assert "hypothesize" in late_payload["available_tools"]
    assert not late_payload["context_pack"].get("epistemic_state", {}).get("hypotheses")
    assert [row.get("content") for row, _ in late_units] == [
        "Begin with the local table.", GDA_EARLY, "Compare a legal view and an unavailable target.",
        *(f"Check independent local evidence at step {turn}." for turn in (4, 5, 6)),
    ]
    [(_, first_results)] = [(row, tools) for row, tools in early_units if row.get("content") == GDA_EARLY]
    [(historical, later_results)] = [(row, tools) for row, tools in late_units if row.get("content") == GDA_EARLY]
    assert calls_of(historical) == list(outcome["query_calls"])
    assert len(first_results) == len(later_results) == 2
    assert all(row["delivery_context"] == "HISTORICAL_REQUEST" for row in later_results)
    assert SEED_RAW.strip() not in json.dumps(later_results)
    assert source["id"] in json.dumps(later_results)
    assert sum(message["content"].count(SEED_RAW.strip()) for message in late_messages
               if isinstance(message.get("content"), str)) <= 1

    _, mixed = late_units[2]
    assert len(mixed) == 2
    assert mixed[0]["observation_id"] != source["id"]
    assert mixed[0].get("execution_status") == "SUCCEEDED"
    assert mixed[1]["status"].upper() == "REJECTED" and mixed[1]["executed"] is False
    assert "observation_id" not in mixed[1]

    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert tx.get(result.case_id).diagnosis_result.diagnostic_decision == "abstain"
    assert {item.device for item in observations} == set(captures)
    assert budget.used[BudgetResource.NETWORK_READ] == len(captures)
    assert budget.used[BudgetResource.MODEL_RAW_BYTES] == sum(len(value.encode()) for value in captures.values())
    assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 2
    assert len(events(result, "evidence_access")) == 2
    assert not events(result, "cognition_committed")
    assert not events(result, "verification_started")
    deliveries = [row for row in events(result, "evidence_window_delivered") if row["new_coverage_bytes"]]
    assert Counter(row["observation_id"] for row in deliveries) == {
        item.observation_id: 1 for item in observations
    }

    all_records = list(records_on_disk(tmp_path / "p01.db"))
    assistant_records = [record["payload"] for _, _, record in all_records if record["kind"] == "assistant_received"]
    assert [row.get("content") for row in assistant_records] == [
        *(row["content"] for row, _ in late_units), "The candidate is not proven.",
    ]
    assert calls_of(assistant_records[1]) == list(outcome["query_calls"])
    assert [item["id"] for item in assistant_records[1]["tool_calls"]] == ["call-0", "call-1"]
    receipts = events(result, "diagnosis_interaction_assistant_received")
    assert len(receipts) == len(requests)
    assert [_verify_private_frame(tmp_path / "p01.db", event)["payload"] for event in receipts] == assistant_records
    outcomes = [_verify_private_frame(tmp_path / "p01.db", event)
                for event in events(result, "diagnosis_interaction_tool_outcome")]
    assert len(outcomes) == 9
    look_outcomes = [row for row in outcomes if row["binding"]["invocation"] == "diagnosis:1"]
    assert [(row["binding"]["submission_index"], row["payload"]["tool_call_id"])
            for row in look_outcomes] == [(0, "call-0"), (1, "call-1")]
    assert look_outcomes[0]["payload"]["detached_feedback"]["window_source_refs"]
    assert look_outcomes[1]["payload"]["detached_feedback"]["matches"] == []
    [failed] = [item for row in outcomes if (item := json.loads(row["payload"]["content"]))["status"] == "REJECTED"]
    assert failed["code"] == "READ_NOT_AUTHORIZED" and not failed["executed"]
    assert json.loads(outcomes[-1]["payload"]["content"])["decision"] == "ABSTAIN"
    assert GDA_EARLY not in json.dumps(result.diagnosis_trace)
    assert SEED_RAW.strip() not in json.dumps(result.diagnosis_trace)


async def test_native_history_stays_with_initial_delegation_gda_and_each_hva_assignment(tmp_path, monkeypatch):
    captures = {SEED: SEED_RAW, **{device: f"{device} acknowledges one test path.\n" for device in TRANSIT}}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    initial_prose = "Initial-origin deliberation stays in the initial interaction."
    delegated_prose = "Delegation-origin deliberation stays in this child investigation."
    gda_prose = "General-origin deliberation links these two test paths."
    verifier_prose = {device: f"Assignment-origin independent deliberation for {device}." for device in TRANSIT}
    wires = defaultdict(list)
    mechanism = {device: f"The test path through {device} may fail independently." for device in TRANSIT}

    def provider(messages, payload):
        role = messages[0]["content"].splitlines()[0]
        if role == "# Scoping Agent":
            initial = _user_field(messages, payload, "mode") == "INITIAL_SCOPE"
            key = "initial" if initial else "delegated"
            own = wires[key]
            own.append((messages, payload))
            if len(own) == 1:
                return reply_with_prose(
                    initial_prose if initial else delegated_prose,
                    _observe(SEED if initial else TRANSIT[0]),
                )
            assert len(own) == 2
            return (
                tools_reply("handoff", {"handoff_readiness": "PARTIAL"}) if initial
                else tools_reply("report", {"answer_status": "PARTIAL"})
            )

        if role == "# Hypothesis Verification Agent":
            assert {row["device"] for row in _user_field(messages, payload, "exact_targets")} == set(captures)
            device = next(device for device, statement in mechanism.items()
                          if statement == payload["goal"]["proposition"])
            own = wires[device]
            own.append((messages, payload))
            round_no = len(own)
            if device == TRANSIT[0]:
                if round_no == 1:
                    return reply_with_prose(verifier_prose[device], ("request_discovery", {
                        "question": "What is the assigned device's local attachment?",
                        "purpose": "Resolve the observed dependency.",
                        "focus_devices": [device],
                    }))
                round_no -= 1
            if round_no == 1:
                if device == TRANSIT[0]:
                    return tools_reply(*_observe(device))
                return reply_with_prose(verifier_prose[device], _observe(device))
            if round_no == 2:
                window = next(row for row in working_windows(payload, COMMAND) if row["device"] == device)
                return tools_reply("claim", {"claims": [claim(
                    f"{device} returned its local reachability sample.",
                    basis=[window["evidence_ref"]], verdict="SUPPORTED",
                    rationale="The device explicitly reports this local observation.",
                )]})
            assert round_no == 3
            [assessment] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                            if row["kind"] == "claim" and device in row["statement"]]
            return tools_reply("report", {
                "status": "PROVISIONAL", "basis_refs": [assessment["version_ref"]],
                "rationale": "The local fact is grounded; its impact on the case remains uncertain.",
                "unresolved": ["Whether the observed fact explains the complete path."],
            })

        assert role == "# General Diagnosis Agent"
        own = wires["general"]
        own.append((messages, payload))
        if len(own) == 1:
            return reply_with_prose(gda_prose, ("hypothesize", {"hypotheses": [{
                "mechanism": text, "rationale": "Verify the observations on an independent assignment.",
                "fault_targets": [device],
            } for device, text in mechanism.items()]}))
        if len(own) in {2, 3}:
            device = TRANSIT[len(own) - 2]
            hypotheses = {row["fault_targets"][0]: row["version_ref"]
                          for row in payload["context_pack"]["epistemic_state"]["hypotheses"]}
            return tools_reply("verify", {
                "question": mechanism[device], "rationale": "Check this path's independent contribution.",
                "coverage": "full_mechanism", "purpose": "confirm",
                "target_hypotheses": [hypotheses[device]], "focus_devices": [device],
            })
        assert len(own) == 4
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=tuple(captures), operations={READ_CLI},
        question="SEED_CLIENT cannot reach the service.",
        scoping_limits=ScopingLimits(max_reads=2, max_calls=4, case_reserve=()),
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.EVIDENCE_ACCESS: 30},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert {key: len(value) for key, value in wires.items()} == {
        "initial": 2, "general": 4, "delegated": 2, TRANSIT[0]: 4, TRANSIT[1]: 3,
    }
    markers = {"initial": initial_prose, "general": gda_prose, "delegated": delegated_prose, **verifier_prose}
    for key, requests in wires.items():
        for index, (messages, payload) in enumerate(requests):
            units = native_units(messages)
            assert "recent_interactions" not in payload
            present = [row.get("content") for row, _ in units]
            on_wire = json.dumps(messages)
            for owner, marker in markers.items():
                if owner == key and index:
                    assert present.count(marker) == 1
                else:
                    assert marker not in on_wire
            if index == 0:
                assert not units
    with store.transaction(write=False) as tx:
        rows = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert Counter(row.device for row in rows) == dict.fromkeys(captures, 1)
    assert budget.used[BudgetResource.NETWORK_READ] == 3
    assert len(events(result, "verification_started")) == 2
    assert len([row for row in events(result, "verification_report") if row["report_ref"]]) == 2
    assert len([row for row in events(result, "cognition_committed") if row["claims"]]) == 2
    assert len(events(result, "verification_report_delivered")) == 2

    files = list(records_on_disk(tmp_path / "p01.db"))
    owners = {}
    for key, marker in markers.items():
        matching = [(path, record) for path, _, record in files if record["kind"] == "assistant_received"
                    and record["payload"].get("content") == marker]
        if key == "initial":
            assert not matching  # Legacy C0 private record format has not moved.
        else:
            [(path, record)] = matching
            owners[key] = (path.parent, record["binding"]["actor"])
    assert len({path for path, _ in owners.values()}) == len(owners)
    assert len({actor for _, actor in owners.values()}) == len(owners)


async def test_history_authority_loss_does_not_resend_or_rewrite_captured_prose_and_parameters(tmp_path, monkeypatch):
    revoked_text = "Fixture P2 restricted capture line 128A."
    old_prose = f"I observed this exact line: {revoked_text}"
    active_device = TRANSIT[0]
    captures = {SEED: revoked_text + "\n", active_device: "A different currently applicable sample.\n"}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    requests = []
    state = {}
    original_read = DiagnosisReadCoordinator.commit_read
    db = tmp_path / "p01.db"

    async def change_authority_after_real_read(coordinator, admitted, role, *args, **kwargs):
        fresh = await original_read(coordinator, admitted, role, *args, **kwargs)
        if role == "diagnosis.general" and admitted.request.device == active_device:
            session = coordinator.session
            ref = f"ev:{stored_material(session.store, session.case.case_id)[state['old_observation']]}:raw-cli"
            with session.store.transaction() as tx:
                tx.append_invalidation(session.case.case_id, EvidenceInvalidation(
                    evidence_id=ref, kind=InvalidationKind.RELIABILITY,
                    reason="P2 controlled withdrawal of this source",
                    recorded_at=datetime.now(UTC),
                ))
            state["invalidated"] = ref
        return fresh

    monkeypatch.setattr(DiagnosisReadCoordinator, "commit_read", change_authority_after_real_read)

    def provider(messages, payload):
        requests.append((messages, payload))
        turn = len(requests)
        if turn == 1:
            return reply_with_prose("Collect the initial local fact.", _observe(SEED))
        if turn == 2:
            [window] = material_ranges(payload)
            state["old_observation"] = window["ref"]
            return reply_with_prose(old_prose, search(window["ref"], revoked_text))
        if turn == 3:
            assert revoked_text in json.dumps(messages)
            [(path, line, record)] = [
                (path, line, record)
                for path, line, record in records_on_disk(db)
                if record["kind"] == "assistant_received" and record["payload"].get("content") == old_prose
            ]
            state["frozen_frame"] = path, sha256(line).hexdigest(), record["binding"]
            return reply_with_prose("A separate device is still admissible.", _observe(active_device))
        assert turn == 4
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=tuple(captures), operations={READ_CLI},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert len(requests) in {3, 4} and state["invalidated"], result.termination
    if len(requests) == 4:
        messages, payload = requests[-1]
        assert revoked_text not in json.dumps(messages)
        assert revoked_text not in json.dumps(native_units(messages))
        assert payload["interaction_history_omission"]
        assert result.diagnostic_decision == "abstain"
    else:
        assert result.diagnosis_result is None
        assert result.termination["stop_code"] in {
            "MODEL_WIRE_HISTORY_SOURCE_UNAUTHORIZED", "MODEL_WIRE_MATERIAL_UNAUTHORIZED",
        }, result.termination
    [(path, line, saved)] = [
        (path, line, record)
        for path, line, record in records_on_disk(db)
        if record["kind"] == "assistant_received" and record["payload"].get("content") == old_prose
    ]
    assert (path, sha256(line).hexdigest(), saved["binding"]) == state["frozen_frame"]
    assert calls_of(saved["payload"]) == [search(state["old_observation"], revoked_text)]
    assert revoked_text not in json.dumps(result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        [old] = [row for row in tx.observations(result.case_id) if row.device == SEED]
        assert old.observation_id == stored_material(store, result.case_id)[state["old_observation"]]
        [withdrawal] = tx.invalidations(result.case_id, state["invalidated"])
        assert withdrawal.kind is InvalidationKind.RELIABILITY
        assert tx.observation(result.case_id, old.observation_id) == old
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    [stdout] = [row for row in old.raw_output_refs if row.stream == "stdout"]
    assert store.raw_outputs(result.case_id).read_capture(
        stdout.digest, stdout.captured_bytes, account=lambda _: None,
    ) == captures[SEED].encode()
    assert budget.used[BudgetResource.NETWORK_READ] == 2
    assert len(events(result, "diagnosis_read")) == 2
    assert len(events(result, "evidence_access")) == 1
    assert not events(result, "cognition_committed")


async def test_native_input_capacity_omits_whole_units_but_preserves_originals(tmp_path, monkeypatch):
    devices = (SEED, *TRANSIT, "TRANSIT_C", "TRANSIT_D")
    captures = {device: f"P2 bounded test sample for {device}.\n" for device in devices}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    requests = []
    prose = [f"Public statement for capacity control {index}.\n" + "bounded context " * 625
             for index in range(len(devices))]

    def provider(messages, payload):
        requests.append((messages, payload))
        turn = len(requests)
        if turn == 1:
            # Only the test's request cap changes, after the initial template body
            # is known. The one current group fits; including all old units does not.
            wire = json.loads((tmp_path / "sdk-01.json").read_bytes())
            baseline = len(json.dumps(
                {"messages": messages, "tools": wire["tools"]}, separators=(",", ":"),
            ).encode())
            monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", baseline + 30_000)
        if turn <= len(devices):
            return reply_with_prose(prose[turn - 1], _observe(devices[turn - 1]))
        assert turn == len(devices) + 1
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=devices, operations={READ_CLI}, first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert len(requests) == len(devices) + 1
    messages, payload = requests[-1]
    omission = payload["interaction_history_omission"]
    assert omission["input_capacity"] > 0
    assert sum(last - first + 1 for first, last in omission["authorized_ordinals_not_expanded"]) == (
        omission["input_capacity"]
    )
    active_units = native_units(messages)
    present = [row.get("content") for row, _ in active_units]
    assert 0 < len(present) < len(prose)
    assert present[-1] == prose[-1]  # The current complete exchange must still be present.
    assert [prose.index(text) for text in present] == sorted(prose.index(text) for text in present)
    raw_db = tmp_path / "p01.db"
    received = events(result, "diagnosis_interaction_assistant_received")
    for content, event in zip(prose, received[:-1], strict=True):
        assert _verify_private_frame(raw_db, event)["payload"]["content"] == content
    assert len(events(result, "diagnosis_read")) == len(devices)
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == len(devices)


async def test_trusted_gda_response_is_privately_durable_before_receipt_write_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: SEED_RAW}))
    original_append = DomainTransaction.append_diagnosis_event
    proposed = {}
    prose = "A locally visible route suggests a candidate, pending a valid receipt."
    turns = []

    def fail_receipt(tx, case_id, sequence, event):
        if event["kind"] == "evidence_window_delivered" and event["payload"].get("invocation") == "diagnosis:1":
            raise OSError("P2 controlled durable Receipt failure.")
        return original_append(tx, case_id, sequence, event)

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_receipt)

    def provider(messages, payload):
        turns.append(messages)
        if len(turns) == 1:
            return tools_reply(*_observe(SEED))
        [window] = material_ranges(payload)
        proposed.update({"hypotheses": [{
            "mechanism": "The device's next hop might not be forwarding the tested traffic.",
            "rationale": "The local route itself is present.", "fault_targets": [SEED],
            "basis_refs": [window["evidence_ref"]],
        }]})
        return reply_with_prose(prose, ("hypothesize", proposed))

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(tmp_path, monkeypatch, dispatch, devices=(SEED,), operations={READ_CLI})
    if errors:
        raise errors[0]
    assert len(turns) == 2 and result.diagnosis_result is None
    assert "P2 controlled durable Receipt failure." in result.termination["reason"]
    [observed] = events(result, "diagnosis_read")
    assert observed["physical_reads"] == 1
    assert not events(result, "cognition_committed")
    assert not events(result, "evidence_window_delivered")
    with store.transaction(write=False) as tx:
        trace = tx.diagnosis_events(result.case_id)
        [row] = tx.observations(result.case_id)
        assert row.observation_id == observed["observation_id"]
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    indexes = {event["kind"]: index for index, event in enumerate(trace)
               if event["payload"].get("invocation") == "diagnosis:1"}
    assert indexes["diagnosis_interaction_assistant_received"] < indexes["model_response_acknowledged"]
    frame = _verify_private_frame(tmp_path / "p01.db", trace[indexes["diagnosis_interaction_assistant_received"]]["payload"])
    assert frame["payload"]["content"] == prose
    assert calls_of(frame["payload"]) == [("hypothesize", proposed)]
    assert prose not in json.dumps(trace)


async def test_gda_private_tool_append_failure_preserves_real_partial_batch_and_stops(tmp_path, monkeypatch):
    devices = (SEED, *TRANSIT)
    captures = {device: f"Archived batch result from {device}.\n" for device in devices}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    original_write = model_debug.os.write
    failed = []
    actual = []
    prose = "Attempt three independent device observations."

    def fail_second_append(fd, data):
        if b'"kind":"tool_outcome"' in data and b'"tool_call_id":"call-1"' in data:
            record = json.loads(data)
            if record["binding"]["role"] == "diagnosis.general":
                failed.append(record)
                raise OSError("Controlled private filesystem append failure.")
        return original_write(fd, data)

    monkeypatch.setattr(model_debug.os, "write", fail_second_append)

    def provider(messages, payload):
        actual.append(messages)
        assert len(actual) == 1, "No request is legal after a required outcome append fails"
        return reply_with_prose(prose, *(_observe(device) for device in devices))

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=devices, operations={READ_CLI}, first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert len(actual) == 1 and result.diagnosis_result is None
    assert "DIAGNOSIS_INTERACTION_ARCHIVE_FAILED" in result.termination["reason"]
    assert result.termination["stage"] == "HOST_EXECUTION"
    assert [row["request"]["device"] for row in events(result, "diagnosis_read")] == list(devices[:2])
    assert not events(result, "diagnosis_read_reused")
    assert not events(result, "evidence_window_delivered")
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert [row.device for row in observations] == list(devices[:2])
    assert budget.used[BudgetResource.NETWORK_READ] == 2
    assert budget.used[BudgetResource.LLM_CALL] == 2  # Task + actual Assistant.
    assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    [failed_frame] = failed
    failed_payload = json.loads(failed_frame["payload"]["content"])
    assert failed_payload["observation_id"] == observations[1].observation_id and failed_payload["executed"]
    assert failed_frame["binding"]["submission_index"] == 1
    db = tmp_path / "p01.db"
    private_group = list(records_on_disk(db))
    assert [row["kind"] for _, _, row in private_group] == ["assistant_received", "tool_outcome"]
    assert len({path for path, _, _ in private_group}) == 1
    [proposal] = events(result, "diagnosis_interaction_assistant_received")
    assert calls_of(_verify_private_frame(db, proposal)["payload"]) == [_observe(device) for device in devices]
    saved, unavailable = events(result, "diagnosis_interaction_tool_outcome")
    [first_observation, _] = observations
    first = _verify_private_frame(db, saved)
    assert first["payload"]["tool_call_id"] == "call-0"
    assert json.loads(first["payload"]["content"])["observation_id"] == first_observation.observation_id
    assert unavailable["record"] == {"status": "UNAVAILABLE"}
    assert failed_frame["prefix_sha256"] == sha256(b"".join(line for _, line, _ in private_group)).hexdigest()
    assert "Controlled private filesystem append failure." not in json.dumps(result.diagnosis_trace)
