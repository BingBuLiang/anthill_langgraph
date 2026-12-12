"""P3 typed recall through the actual Mock SDK, live Case authority, and SQLite."""

from native_tool_fixture import stored_material
import json

from test_r1_multihop_integration import _checked_wire
from test_realignment_p2_native_history import native_units, reply_with_prose, search
from test_runtime_p01 import events, run_case, tools_reply

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.contracts.enums import BudgetResource

ABSTAIN = {"decision": "abstain", "summary": "The candidate mechanism remains unresolved."}
EARLY = "An unrelated configuration is not sufficient to distinguish the failure."
V1 = "The inbound filter drops the route before local selection."
V2 = "The backup filter drops the route when the primary peer is unavailable."
NEEDLE = "route-map FROM-ISP deny 5"


def recall(kind, ref, cursor=None):
    return tools_reply("look", {"request": {
        "operation": "recall", "target": {"kind": kind, "ref": ref},
        **({"cursor": cursor} if cursor else {}),
    }})


def look_view(payload):
    return payload["context_pack"]["evidence_access_feedback"]


async def test_gda_recalls_authorized_interaction_and_old_hypothesis_without_redelivery(
    tmp_path, monkeypatch,
):
    collected = {}
    wires = []

    def provider(messages, payload):
        wires.append(payload)
        turn = len(wires)
        pack = payload["context_pack"]
        if turn == 1:
            assert not payload["committed_hypothesis_refs"]
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Inspect the policy and prefix list.",
            })
        if turn == 2:
            [window] = material_ranges(payload)
            collected["obs"] = window["ref"]
            return reply_with_prose(EARLY, search(collected["obs"], "not-in-this-capture"))
        if turn == 3:
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": V1, "rationale": "An inbound deny is present.", "fault_targets": ["CE"],
            }]})
        [node] = pack["epistemic_state"]["hypotheses"]
        if turn == 4:
            collected["v1"] = node["version_ref"]
            return tools_reply("revise", {"ref": node["version_ref"], "mechanism": V2})
        if turn == 5:
            assert node["mechanism"] == V2
            return recall("interaction", "diagnosis:1")
        if turn == 6:
            feedback = look_view(payload)
            assert feedback["status"] == "OK", feedback
            [history] = feedback["interactions"]
            assert history["historical"] and history["invocation"] == "diagnosis:1"
            assert history["assistant"]["content"] == EARLY
            [call] = history["assistant"]["tool_calls"]
            [outcome] = history["outcomes"]
            assert outcome["tool_call_id"] == call["id"]
            assert outcome["result"]["evidence_access_feedback"]["matches"] == []
            assert EARLY not in [row.get("content") for row, _ in native_units(messages)]
            return recall("cognition", collected["v1"])
        assert turn == 7
        assert node["mechanism"] == V2
        feedback = look_view(payload)
        assert feedback["status"] == "OK", feedback
        [old] = feedback["cognition_graph"]["nodes"]
        assert old["historical"] and old["mechanism"] == V1
        assert old["version_ref"] != node["version_ref"]
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(tmp_path, monkeypatch, dispatch)
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    access = [row for row in events(result, "evidence_access") if row["operation"] == "recall"]
    assert len(access) == 2 and all(row["status"] == "OK" and not row["windows"] for row in access)
    assert all(row["usage"] == {"EVIDENCE_ACCESS": 1} for row in access)
    assert not events(result, "verification_started")
    assert len(events(result, "cognition_committed")) == 2
    receipts = events(result, "evidence_window_delivered")
    assert {row["invocation"] for row in receipts} == {"diagnosis:1"}
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert len(tx.observations(result.case_id)) == 1


async def test_gda_recall_rejects_foreign_selector_or_cursor_on_actual_wire(tmp_path, monkeypatch):
    wires = []

    def provider(messages, payload):
        wires.append(payload)
        if len(wires) == 1:
            return recall("interaction", "diagnosis.verifier:0")
        if len(wires) == 2:
            result = look_view(payload)
            assert result["code"] == "RECALL_UNAVAILABLE"
            assert "diagnosis.verifier:0" not in json.dumps(result)
            return recall("symptom", "service", "e" * 32)
        assert len(wires) == 3
        assert look_view(payload)["code"] == "EVIDENCE_CURSOR_MISMATCH"
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, _ = await run_case(tmp_path, monkeypatch, dispatch)
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert not events(result, "evidence_window_delivered")
    assert not events(result, "cognition_committed")
    assert not events(result, "diagnosis_read")



async def test_oldest_of_49_current_refutations_recalled_on_production_wire(tmp_path, monkeypatch):
    import test_runtime_p01 as runtime_fixture
    from test_r1_multihop_integration import SEED, TRANSIT, _environment, _observe

    from anthill.contracts.network import READ_CLI

    devices = (SEED, *TRANSIT, "TRANSIT_C", "TRANSIT_D")
    assert len(devices) == 5
    samples = {name: "Identical fixture bytes from separate observables.\n" for name in devices}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(samples))
    candidates = [f"Trial mechanism {index:02d} on a candidate path." for index in range(10)]
    captured = {}
    pages = []
    gda = []

    def provider(_messages, payload):
        gda.append(payload)
        turn = len(gda)
        if turn == 1:
            return tools_reply(_observe(devices[0])[0], _observe(devices[0])[1],
                               *(_observe(name) for name in devices[1:]))
        if turn == 2:
            windows = material_ranges(payload)
            assert {row["device"] for row in windows} == set(devices)
            captured["sources"] = [row["evidence_ref"] for row in windows]
            assert len(set(captured["sources"])) == len(devices)
            assert len({row["text"] for row in windows}) == 1
        if turn in (2, 3):
            batch = candidates[:8] if turn == 2 else candidates[8:]
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": mechanism, "rationale": "Check an alternate path.",
                "fault_targets": [SEED],
            } for mechanism in batch]})

        pack = payload["context_pack"]
        if turn == 4:
            captured["known"] = {
                row["mechanism"]: row["version_ref"]
                for row in pack["epistemic_state"]["hypotheses"]
            }
        known = captured["known"]
        assert len(known) == 10
        h0 = known[candidates[0]].split("@")[0]
        if 4 <= turn <= 7:
            refutes = [
                {"source_ref": evidence, "target_ref": known[h], "relation": "REFUTES",
                 "reason": "The corresponding synthetic independent condition contradicts this candidate."}
                for h in candidates for evidence in captured["sources"]
            ][:49]
            relations = refutes + [
                {"source_ref": evidence, "target_ref": known[candidates[0]], "relation": "SUPPORTS",
                 "reason": "A different part of the same observation supports a limited condition."}
                for evidence in captured["sources"]
            ]
            relations.append({
                "source_ref": captured["sources"][0], "target_ref": known[candidates[1]],
                "relation": "SUPPORTS", "reason": "The same capture supports the alternate candidate.",
            })
            offset = (turn - 4) * 16
            return tools_reply("relate", {"relations": relations[offset:offset + 16]})
        if turn == 8:
            graph = pack["cognition_graph"]
            assert h0 in graph["recall_targets"]
            assert len(graph["relations"]) == 48
            assert not any(row["source"]["ref"] == captured["sources"][0] and row["target"]["ref"] == h0
                           for row in graph["relations"])
            return recall("cognition", h0)
        if turn in (9, 10):
            feedback = look_view(payload)
            assert feedback["status"] == "OK", feedback
            graph = feedback["cognition_graph"]
            pages.append(graph)
            if turn == 9:
                return recall("cognition", h0, feedback["next_cursor"])
            return tools_reply("respond", ABSTAIN)
        raise AssertionError(f"Unexpected GDA turn {turn}")

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=devices,
        operations={READ_CLI}, first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert not events(result, "verification_started")
    relations = [row for entry in events(result, "cognition_committed")
                 for row in entry["relations"] if row["relation"] == "REFUTES"]
    assert len(relations) == 49
    e1 = captured["sources"][0]
    index = stored_material(store, result.case_id)
    typed_links = {(row["source"]["ref"], row["target"]["ref"], row["relation"])
                   for entry in events(result, "cognition_committed") for row in entry["relations"]}
    assert (index[e1], captured["known"][candidates[0]].split("@")[0], "REFUTES") in typed_links
    assert (index[e1], captured["known"][candidates[1]].split("@")[0], "SUPPORTS") in typed_links
    for payload in gda:
        windows = material_ranges(payload)
        e1_windows = [row for row in windows if row.get("evidence_ref") == e1]
        assert len(e1_windows) <= 1
    first, second = ({(index.get(row["source"]["ref"], row["source"]["ref"]), row["relation"]) for row in page["relations"]}
                     for page in pages)
    assert first and second and not first & second
    assert (relations[0]["source"]["ref"], "REFUTES") in first
    assert len(first | second) == 10
    assert not any(row["invocation"] in {"diagnosis:8", "diagnosis:9"}
                   for row in events(result, "evidence_window_delivered"))
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == len(devices)



async def test_historical_hypothesis_does_not_reveal_revoked_producing_source(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    import test_runtime_p01 as runtime_fixture
    from test_r1_multihop_integration import SEED, TRANSIT, _environment, _observe

    from anthill.case.orchestration.read_coordinator import DiagnosisReadCoordinator
    from anthill.contracts.network import READ_CLI
    from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind

    active = TRANSIT[0]
    hidden = "P3 private withdrawn literal 84Z."
    samples = {SEED: hidden + "\n", active: "P3 separate applicable source.\n"}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(samples))
    original = DiagnosisReadCoordinator.commit_read
    state = {}
    wires = []

    async def withdraw_old_read(coordinator, admitted, role, *args, **kwargs):
        result = await original(coordinator, admitted, role, *args, **kwargs)
        if role == "diagnosis.general" and admitted.request.device == active:
            session = coordinator.session
            ref = f"ev:{stored_material(session.store, session.case.case_id)[state['observation']]}:raw-cli"
            with session.store.transaction() as tx:
                tx.append_invalidation(session.case.case_id, EvidenceInvalidation(
                    evidence_id=ref, kind=InvalidationKind.RELIABILITY,
                    reason="Controlled source withdrawal.", recorded_at=datetime.now(UTC),
                ))
        return result

    monkeypatch.setattr(DiagnosisReadCoordinator, "commit_read", withdraw_old_read)

    def provider(messages, payload):
        wires.append(payload)
        turn = len(wires)
        if turn == 1:
            return tools_reply(*_observe(SEED))
        if turn == 2:
            [window] = material_ranges(payload)
            state["observation"] = window["ref"]
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": f"The local hypothesis originally depended on {hidden}",
                "rationale": "The original evidence might guide the investigation.",
                "fault_targets": [SEED],
            }]})
        [row] = payload["context_pack"]["epistemic_state"]["hypotheses"]
        if turn == 3:
            state["v1"] = row["version_ref"]
            return tools_reply("revise", {"ref": row["version_ref"], "mechanism": V2,
                                          "rationale": "The corrected mechanism does not rely on it."})
        if turn == 4:
            return tools_reply(*_observe(active))
        assert row["mechanism"] == V2
        assert hidden not in json.dumps(messages)
        if turn == 5:
            return recall("cognition", state["v1"])
        assert turn == 6
        assert look_view(payload)["code"] == "RECALL_UNAVAILABLE"
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=tuple(samples), operations={READ_CLI},
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert len(wires) == 6
    assert len(events(result, "cognition_committed")) == 2
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 2
        assert tx.invalidations(result.case_id, f"ev:{stored_material(store, result.case_id)[state['observation']]}:raw-cli")


async def test_capacity_omission_advertises_exact_authorized_recall_invocation(tmp_path, monkeypatch):
    import test_runtime_p01 as runtime_fixture
    from test_r1_multihop_integration import SEED, TRANSIT, _environment, _observe

    from anthill.contracts.network import READ_CLI
    from anthill.infrastructure.agent_backends import structured_openai

    devices = (SEED, *TRANSIT, "TRANSIT_C", "TRANSIT_D")
    samples = {name: f"P3 captured on {name}.\n" for name in devices}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(samples))
    prose = [f"P3 historic capacity marker {i}. " + "bounded retained words " * 370
             for i in range(len(devices))]
    wires = []
    state = {}

    def provider(messages, payload):
        wires.append(payload)
        turn = len(wires)
        if turn == 1:
            wire = json.loads((tmp_path / "sdk-01.json").read_bytes())
            baseline = len(json.dumps(
                {"messages": messages, "tools": wire["tools"]}, separators=(",", ":"),
            ).encode())
            monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", baseline + 28_000)
        if turn <= len(devices):
            return reply_with_prose(prose[turn - 1], _observe(devices[turn - 1]))
        if turn == len(devices) + 1:
            omission = payload["interaction_history_omission"]
            assert "diagnosis:0" in omission["recall_invocations"]
            assert prose[0] not in [row.get("content") for row, _ in native_units(messages)]
            state["invocation"] = omission["recall_invocations"][0]
            return recall("interaction", state["invocation"])
        assert turn == len(devices) + 2
        [item] = look_view(payload)["interactions"]
        assert item["invocation"] == state["invocation"]
        assert item["assistant"]["content"] == prose[0]
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, _ = await run_case(
        tmp_path, monkeypatch, dispatch, devices=devices,
        operations={READ_CLI}, first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert len(events(result, "diagnosis_read")) == len(devices)



async def test_other_symptom_and_report_recall_preserve_both_candidates(tmp_path, monkeypatch):
    from test_p4_a_1_vertical_slices import inspect_stdout
    from test_runtime_p01 import completion

    state = {"gda": 0}

    def provider(messages, payload):
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            assert not payload["context"].get("evidence_access_options", {}).get("recall")
            window = next((row for row in material_ranges(payload)
                           if NEEDLE in row["text"]), None)
            if not window:
                return tools_reply("look", {"request": inspect_stdout(state["observation"], NEEDLE)["request"]})
            return tools_reply("report", {
                "status": "REFUTED", "basis_refs": [window["source_ref"]],
                "rationale": "This fixture refutes the claimed policy premise.",
                "unresolved": ["The unrelated second symptom was outside this assignment."],
            })

        state["gda"] += 1
        turn = state["gda"]
        if turn == 1:
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read the separate import predicates.",
            })
        if turn == 2:
            [window] = material_ranges(payload)
            state["observation"] = window["ref"]
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": item, "rationale": "Check independently.", "fault_targets": ["CE"],
            } for item in (V1, V2)]})
        pack = payload["context_pack"]
        known = {row["ref"]: row for row in pack["epistemic_state"]["hypotheses"]}
        assert len(known) == 2 and all(not row.get("evidence_assessment") for row in known.values())
        if turn == 3:
            state["first"] = next(row["ref"] for row in known.values() if row["mechanism"] == V1)
            return tools_reply("verify", {
                "question": "Does the independent policy inspection support the first candidate?",
                "rationale": "This can rule out the first candidate without deciding the second.",
                "coverage": "full_mechanism", "purpose": "challenge",
                "target_hypotheses": [known[state["first"]]["version_ref"]],
                "focus_devices": ["CE"], "reference_cues": [state["observation"]],
            })
        if turn == 4:
            report = payload["feedback"]
            assert report["target_ref"] == state["first"] and report["status"] == "REFUTED"
            state["report"] = report["report_ref"]
            [alternate] = [item for item in pack["diagnosis_goal"]["symptoms"]
                           if item["description"] == "Check the separate alternate route."]
            state["symptom"] = alternate["symptom_id"]
            return recall("symptom", state["symptom"])
        if turn == 5:
            feedback = look_view(payload)
            [symptom] = feedback["symptoms"]
            assert symptom["symptom_id"] == state["symptom"] == "symptom-2"
            assert "hypothesis_refs" not in symptom
            assert state["report"] in pack["conclusion_readiness"][state["first"]][
                "full_mechanism_refutation_refs"
            ]
            return recall("cognition", state["report"])
        assert turn == 6
        [report] = look_view(payload)["verification_reports"]
        assert report["report_ref"] == state["report"]
        assert report["applicable"] and report["status"] == "REFUTED"
        assert report["unresolved"] == ["The unrelated second symptom was outside this assignment."]
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)

    def two_symptoms(request):
        if "tools" not in json.loads(request.content):
            return completion(content={"goal": {"symptoms": [
                {"symptom_id": "s1", "description": "Check the primary route.", "object_hints": ["CE"]},
                {"symptom_id": "s2", "description": "Check the separate alternate route.", "object_hints": ["CE"]},
            ]}, "seed_hints": ["CE"]})
        return dispatch(request)

    result, _ = await run_case(tmp_path, monkeypatch, two_symptoms)
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert len(events(result, "verification_started")) == 1
    [delivered] = events(result, "verification_report_delivered")
    assert delivered["report_ref"] == state["report"]
    assert len(events(result, "cognition_committed")) == 1
