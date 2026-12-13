"""Read association contract on the actual native Wire and durable read path."""

import json

import pytest
from test_runtime_p01 import SCOPING, completion, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.contracts.enums import BudgetResource
from anthill.network.gateway import GatekeepingReadGateway

READS = {
    "cli": {"device": "CE", "command": "show ip ospf neighbor json"},
    "structured": {"device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"}},
}
CANDIDATE = {
    "mechanism": "The local routing policy could explain the symptom.",
    "rationale": "Verify the currently applied state.",
    "fault_targets": ["CE"],
}


@pytest.mark.parametrize("role", ("gda", "hva"))
@pytest.mark.parametrize("read_type", READS)
@pytest.mark.parametrize(
    "mode",
    (
        "T01",
        "T02",
        "T03",
        "T04",
        "T05",
        "T07",
        "T08",
        "T10",
        "T11",
        "T12",
        "T14a",
        "T14b",
        "T17",
        "T18",
        "T17c",
        "T18c",
        "T17e",
        "T18e",
        "T19",
        "T20",
        "reuse",
        "batch",
    ),
)
async def test_read_reference_wire(tmp_path, monkeypatch, role, read_type, mode):
    if mode.startswith("T14") and role != "gda":
        pytest.skip("T14 concerns GDA snapshot applicability.")
    if (
        mode in {"T17c", "T18c"}
        and read_type != "cli"
        or mode in {"T17e", "T18e"}
        and read_type != "structured"
    ):
        pytest.skip("Control applies to the corresponding read operation.")
    calls, captures, sent = [], [], []
    gda = hva = 0
    graph_ref = competing_ref = first_ref = None
    original_read = GatekeepingReadGateway._execute_read

    async def record_read(self, request, **kwargs):
        calls.append(request.request_id)
        return await original_read(self, request, **kwargs)

    monkeypatch.setattr(GatekeepingReadGateway, "_execute_read", record_read)

    def provider(request):
        nonlocal gda, hva, graph_ref, competing_ref, first_ref
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        names = {x["function"]["name"] for x in wire["tools"]}
        is_hva = messages[0]["content"].startswith("# Hypothesis Verification Agent")
        if messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply(
                "handoff",
                {
                    "sufficiency": "PARTIAL",
                    "summary": "The initial environment is available.",
                    "unresolved": ["The relevant routing state has not been sampled."],
                },
            )
        if not is_hva:
            gda += 1
            if gda == 1:
                hypotheses = [CANDIDATE]
                if mode in {"T08", "T11"}:
                    hypotheses.append(
                        {
                            **CANDIDATE,
                            "mechanism": "A competing route-selection condition might apply.",
                        }
                    )
                return tools_reply("hypothesize", {"hypotheses": hypotheses})
            if gda == 2:
                nodes = payload["context_pack"]["epistemic_state"]["hypotheses"]
                graph_ref = next(
                    h["version_ref"] for h in nodes if h["mechanism"] == CANDIDATE["mechanism"]
                )
                competing_ref = next(
                    (h["version_ref"] for h in nodes if h["version_ref"] != graph_ref), None
                )
                if mode.startswith("T14"):
                    first_ref = graph_ref
                    update = {
                        "ref": graph_ref,
                        "rationale": "The earlier interpretation needs refinement.",
                    }
                    if mode == "T14b":
                        update["mechanism"] = (
                            "A different local policy mechanism could explain the symptom."
                        )
                    return tools_reply("revise", update)
                if role == "hva":
                    goal = (
                        {
                            "coverage": "premise",
                            "purpose": "distinguish",
                            "target_hypotheses": [graph_ref, competing_ref],
                        }
                        if mode == "T11"
                        else {"coverage": "full_mechanism", "target_hypotheses": [graph_ref]}
                    )
                    return tools_reply(
                        "verify",
                        {
                            **goal,
                            "focus_devices": ["CE"],
                            "question": "Does the mechanism hold?",
                            "rationale": "Make an independent assessment.",
                        },
                    )
            if mode.startswith("T14") and gda == 3:
                [current] = payload["context_pack"]["epistemic_state"]["hypotheses"]
                assert current["version_ref"].endswith("@2")
                assert current.get("mechanism_version", 1) == (2 if mode == "T14b" else 1)
            if (
                gda
                not in (
                    {2, 3} if mode in {"T20", "reuse"} else {3} if mode.startswith("T14") else {2}
                )
            ) or role == "hva":
                if role == "gda":
                    captures.append(messages)
                return tools_reply(
                    "respond", {"decision": "abstain", "summary": "No attribution made."}
                )
        else:
            hva += 1
            if hva > (2 if mode in {"T20", "reuse"} else 1):
                captures.append(messages)
                return tools_reply(
                    "report", {"status": "UNDETERMINED", "rationale": "No attribution made."}
                )
            assert payload["goal"]["hypothesis_refs"] == (
                [graph_ref, competing_ref] if mode == "T11" else [graph_ref]
            )
        assert "observe" in names
        assert graph_ref and graph_ref.endswith("@1")
        ref = graph_ref.removesuffix("@1")
        arg = {**READS[read_type], "purpose": "Collect local material."}
        if mode in {"T17", "T18"}:
            arg["device"] = "NO_SUCH_DEVICE"
        if mode in {"T17c", "T18c"}:
            arg["command"] = "show configuration-that-is-not-in-the-catalog"
        if mode in {"T17e", "T18e"}:
            arg["evidence_refs"] = ["ev:unavailable"]
        if mode not in {"T03", "T18", "T18c", "T18e"}:
            arg["hypothesis_refs"] = {
                "T01": [graph_ref],
                "T02": [ref],
                "T04": [],
                "T05": [ref + "@2"],
                "T07": ["hyp:unavailable"],
                "T08": [competing_ref] if role == "hva" else ["hyp:other-case@1"],
                "T10": [graph_ref, "hyp:unavailable@1"],
                "T11": [graph_ref, competing_ref],
                "T12": [ref + "@01"],
                "T14a": [first_ref],
                "T14b": [first_ref],
                "T17": [graph_ref],
                "T17c": [graph_ref],
                "T17e": [graph_ref],
                "reuse": [graph_ref],
                "batch": [ref + "@2"],
                "T19": [graph_ref],
                "T20": [ref + "@2"] if not sent else [graph_ref],
            }[mode]
        response = tools_reply("observe", arg)
        envelope = response.json()
        call = envelope["choices"][0]["message"]["tool_calls"][0]
        call["id"] = f"read-attempt-{len(sent) + 1}"
        sent.append(call)
        if mode in {"batch", "T19"}:
            other = next(k for k in READS if k != read_type)
            second_args = (
                {**READS[other], "purpose": arg["purpose"], "hypothesis_refs": [graph_ref]}
                if mode == "T19"
                else {**arg, "hypothesis_refs": [graph_ref]}
            )
            valid = {
                **call,
                "id": "read-attempt-2",
                "function": {
                    **call["function"],
                    "arguments": json.dumps(second_args),
                },
            }
            sent.append(valid)
        return completion(calls=list(sent) if mode in {"batch", "T19"} else [call])

    quotas = {BudgetResource.NETWORK_READ: 1} if mode == "T19" else None
    result, store = await run_case(tmp_path, monkeypatch, provider, quotas=quotas)
    successful = mode in {"T01", "T02", "T03", "T04", "T11", "T19", "T20", "reuse", "batch"}
    assert len(calls) == int(successful)
    assert result.termination["verification_budget_used"].get("NETWORK_READ", 0) == int(successful)
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
        journal = tx.diagnosis_events(result.case_id)
    assert len(observations) == int(successful)
    assert captures
    history = captures[0]
    results = []
    for call in sent:
        (assistant_index,) = [
            i for i, m in enumerate(history) if call in (m.get("tool_calls") or [])
        ]
        result_message = next(
            m for m in history[assistant_index + 1 :] if m.get("tool_call_id") == call["id"]
        )
        results.append(json.loads(result_message["content"]))
    feedback = results[-1]
    events_by_kind = "verification_read_admitted" if role == "hva" else "diagnosis_turn"
    admitted = [
        e["payload"]
        for e in journal
        if e["kind"] == events_by_kind and "hypothesis_refs" in e["payload"]
    ]
    receipts = [
        e["payload"]
        for e in journal
        if e["kind"] == "evidence_window_delivered"
        and any(o.observation_id == e["payload"]["observation_id"] for o in observations)
    ]
    if successful:
        if mode == "reuse":
            assert len(sent) == 2 and (
                "REUSED" in json.dumps(results[-1]).upper() or results[-1].get("reused") is True
            )
        entry = admitted[0]
        assert len(admitted) == 1 or mode == "reuse"
        expected_refs = (
            [ref.removesuffix("@1") for ref in (graph_ref, competing_ref)]
            if mode == "T11"
            else [graph_ref.removesuffix("@1")]
            if mode in {"T01", "T02", "T19", "T20", "reuse", "batch"}
            else []
        )
        assert entry["hypothesis_refs"] == expected_refs
        if mode == "T19":
            assert len(sent) == 2 and "NETWORK_READ" in json.dumps(results[1])
        if mode in {"T20", "batch"}:
            assert len(sent) == 2 and "HYPOTHESIS" in json.dumps(results[0])
            assert len(calls) == 1
        assert receipts, (role, read_type, feedback, [e["kind"] for e in journal])
    else:
        assert not admitted and not receipts
        expected = {
            "T05": "HYPOTHESIS_OUTSIDE_SCOPE" if role == "hva" else "HYPOTHESIS_NOT_DELIVERED",
            "T07": "DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS",
            "T08": "DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS",
            "T14a": "HYPOTHESIS_STALE",
            "T14b": "HYPOTHESIS_STALE",
            "T10": "DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS",
            "T12": "HYPOTHESIS_WRONG_TYPE",
        }.get(mode)
        if expected:
            assert expected in json.dumps(feedback)
        else:
            assert feedback.get("status") == "REJECTED" or feedback.get("outcome") == "REJECTED"
    print(
        json.dumps(
            {
                "case": [role, read_type, mode],
                "call": sent,
                "feedback": results,
                "refs": admitted[0]["hypothesis_refs"] if admitted else [],
                "gateway_calls": calls,
                "network_read": int(successful),
                "observations": len(observations),
                "receipts": [r["receipt_id"] for r in receipts],
            }
        )
    )


async def test_gda_reads_with_confirmed_folded_hypothesis(tmp_path, monkeypatch):
    gda = 0
    reference = original = None
    seed = None
    observed_fold = False

    def provider(request):
        nonlocal gda, reference, original, seed, observed_fold
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        gda += 1
        if gda == 1:
            return tools_reply("observe", {**READS["structured"], "purpose": "Read policy state."})
        if gda == 2:
            [seed] = material_ranges(payload)
            return tools_reply(
                "hypothesize",
                {
                    "hypotheses": [
                        CANDIDATE,
                        {
                            **CANDIDATE,
                            "mechanism": "A different route-selection condition might apply.",
                        },
                    ]
                },
            )
        nodes = payload["context_pack"]["epistemic_state"]["hypotheses"]
        if gda == 3:
            original = next(h for h in nodes if h["mechanism"] == CANDIDATE["mechanism"])
            return tools_reply(
                "revise",
                {
                    "ref": original["version_ref"],
                    "status": "REFUTED",
                    "rationale": "The delivered local configuration does not match.",
                    "basis_refs": [seed["evidence_ref"]],
                },
            )
        candidate = next(h for h in nodes if h["ref"] == original["ref"])
        if gda == 4:
            reference = candidate["version_ref"]
            return tools_reply(
                "look",
                {
                    "request": {
                        "operation": "search",
                        "observation_ids": [seed["ref"]],
                        "query": "route-map",
                    }
                },
            )
        if gda == 5:
            observed_fold = candidate.get("visibility") == "FOLDED" and "mechanism" not in candidate
            assert observed_fold
            return tools_reply(
                "observe",
                {
                    **READS["cli"],
                    "purpose": "Test a remaining network question.",
                    "hypothesis_refs": [reference],
                },
            )
        return tools_reply("respond", {"decision": "abstain", "summary": "No attribution made."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert observed_fold
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2
        journal = tx.diagnosis_events(result.case_id)
    assert result.termination["verification_budget_used"]["NETWORK_READ"] == 2
    [read] = [
        e["payload"]
        for e in journal
        if e["kind"] == "diagnosis_turn" and e["payload"].get("hypothesis_refs")
    ]
    assert read["action"]["request"]["hypothesis_refs"] == [reference]
    assert read["hypothesis_refs"] == [original["ref"]]


@pytest.mark.parametrize("read_type", READS)
async def test_hva_cannot_read_after_assignment_revocation(tmp_path, monkeypatch, read_type):
    from anthill.case.orchestration.verification_runner import _VerificationAssignmentSession

    work = None
    gda = 0
    attempt = None
    original = _VerificationAssignmentSession.prepare_worker

    def capture(self, context):
        nonlocal work
        work = self
        return original(self, context)

    monkeypatch.setattr(_VerificationAssignmentSession, "prepare_worker", capture)

    def provider(request):
        nonlocal gda, attempt
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            if attempt is not None:
                return tools_reply("report", {"status": "UNDETERMINED", "rationale": "Stopped."})
            [ref] = payload["goal"]["hypothesis_refs"]
            old_scope = work.host.active_scope
            work.host.revise_scope(
                old_scope.model_copy(update={"revision": old_scope.revision + 1})
            )
            attempt = {
                **READS[read_type],
                "purpose": "Read after grant withdrawal.",
                "hypothesis_refs": [ref],
            }
            return tools_reply("observe", attempt)
        gda += 1
        if gda == 1:
            return tools_reply("hypothesize", {"hypotheses": [CANDIDATE]})
        if gda == 2:
            [h] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply(
                "verify",
                {
                    "coverage": "full_mechanism",
                    "target_hypotheses": [h["version_ref"]],
                    "focus_devices": ["CE"],
                    "question": "Does this hold?",
                    "rationale": "Verify independently.",
                },
            )
        return tools_reply("respond", {"decision": "abstain", "summary": "No attribution made."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert attempt
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
        journal = tx.diagnosis_events(result.case_id)
    assert not result.termination["verification_budget_used"].get("NETWORK_READ")
    assert not any(
        e["kind"] in {"verification_read_dispatching", "evidence_window_delivered"} for e in journal
    )
    assert "ASSIGNMENT_REVOKED" in json.dumps(journal)
