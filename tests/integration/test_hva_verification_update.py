"""Exercise the P2-C function contract through the SDK, Case, and SQLite."""

import json

import pytest
from test_runtime_p01 import CONFIG, SCOPING, completion, events, run_case, tools_reply
from test_runtime_p2a import CLI, HYPOTHESIS, verification_report

from gda_fixtures import material_index, sdk_feedback

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.contracts.enums import BudgetResource, CaseStatus, ObservationStatus
from anthill.diagnosis.general_diagnosis.native_tools import bind_diagnosis_action
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisStop, GeneralDiagnosisAgent


def prepare_independent_hva(monkeypatch, reasoning, verification, *, cli_reads=()):
    from native_tool_fixture import primitive_call

    interpret = VerificationCaseApplication._interpret

    async def interpret_without_model(self, *args, **kwargs):
        return await interpret(self, *args, **{**kwargs, "model": None})

    async def submit_fixed_goal(
        self, *, context_pack, model_input, review_reasoning, review_native_action,
        evidence_delivered, read_cli, verify_hypothesis, required_stop, **kwargs,
    ):
        for revision, request in enumerate(cli_reads):
            model_input(context_pack())
            action = bind_diagnosis_action("observe", request)
            issue = review_native_action(action, revision, required_stop(), ("seed", f"read-{revision}"))
            assert issue is None, issue
            await read_cli(action.request)
        revision = len(cli_reads)
        model_input(context_pack())
        delta = bind_diagnosis_action(*primitive_call("propose_hypotheses", reasoning))
        refs, issue = review_reasoning(delta, revision, required_stop(), ("seed", "reasoning"), False)
        assert issue is None, issue
        wire = model_input(context_pack())
        evidence_delivered({"context_pack": wire}, f"diagnosis:{revision + 1}")
        fixture_refs = {
            row.get("ref", f"local:h{index}"): refs[f"local:h{index}"]
            for index, row in enumerate(reasoning["hypotheses"], start=1)
        }
        action = bind_diagnosis_action(*primitive_call("verify_open", verification(fixture_refs)))
        issue = review_native_action(action, revision + 1, required_stop(), ("seed", "goal"))
        assert issue is None, issue
        await verify_hypothesis(action)
        return DiagnosisStop("ABSTAIN", "Fixture stops after the HVA report.")

    monkeypatch.setattr(VerificationCaseApplication, "_interpret", interpret_without_model)
    monkeypatch.setattr(GeneralDiagnosisAgent, "run", submit_fixed_goal)


async def run_independent_hva(tmp_path, monkeypatch, provider=None, *, model_factory=None, quotas=None):
    def verification(refs):
        return {
            "goal": {"mode": "premise", "question": "Is eth0 listed on CE?",
                     "related_hypotheses": [refs[HYPOTHESIS["ref"]]]},
            "targets": [{"device": CLI["device"]}],
        }

    prepare_independent_hva(monkeypatch, {"hypotheses": [HYPOTHESIS]}, verification)
    return await run_case(
        tmp_path, monkeypatch, provider, model_factory=model_factory, operations={"READ_CLI"},
        question="CE cannot reach 10.10.10.1 via eth0.", quotas=quotas,
    )


async def test_hva_runs_independently_from_admitted_goal(tmp_path, monkeypatch):
    wire_exchanges = []

    def mock_verifier(request):
        wire = json.loads(request.content)
        exchange = {"request": wire}
        wire_exchanges.append(exchange)
        messages = wire["messages"]
        assert messages[0]["content"].startswith("# Hypothesis Verification Agent")
        payload = json.loads(messages[-1]["content"])
        if len(wire_exchanges) == 1:
            response = tools_reply("read_cli", {"request": CLI})
        elif len(wire_exchanges) == 2:
            [source] = payload["context"]["observation_summary"]
            response = tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [source["observation_id"]],
                "stream": "stdout", "byte_range": [0, 24],
            }})
        else:
            assert len(wire_exchanges) == 3
            [window] = payload["evidence_working_set"]
            assert "eth0" in window["text"]
            response = verification_report(payload, window, "SUPPORTED", "The capture lists eth0.")
        exchange["response"] = response.json()
        return response

    result, store = await run_independent_hva(tmp_path, monkeypatch, mock_verifier)
    (tmp_path / "hva-wire.json").write_text(json.dumps(wire_exchanges, indent=2))

    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert [row["role"] for row in events(result, "llm_started")] == ["diagnosis.verifier"] * 3
    assert not any(row["parent_assignment_ref"] for row in events(result, "scoping_started"))
    assert events(result, "scoping_result")[0]["model_calls"] == 0
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
        [observation] = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert persisted == tuple(result.diagnosis_trace)
    [goal] = events(result, "diagnosis_turn")
    [reasoning] = events(result, "cognition_committed")
    [hypothesis] = reasoning["hypotheses"]
    [assignment] = events(result, "verification_assignment")
    [started] = events(result, "verification_started")
    assert assignment["goal"]["hypothesis_refs"] == [hypothesis["ref"]]
    assert assignment["goal"]["goal_id"] == goal["verification_goal_id"]
    ref = assignment["assignment_ref"]
    assert started["assignment_ref"] == observation.task_ref == ref
    assert observation.status is ObservationStatus.SUCCEEDED
    assert observation.raw_archive_status == "AVAILABLE"
    [delivery] = events(result, "evidence_window_delivered")
    assert delivery["actor"] == ref and delivery["observation_id"] == observation.observation_id
    assert delivery["substantive"]
    [report] = [row["payload"] for row in persisted if row["kind"] == "verification_report"]
    assert report["agent_reported"] and report["execution_outcome"] == "COMPLETED"
    assert report["conclusion"] == "SUPPORTED" and report["coverage"] == "PREMISE_ONLY"
    assert report["basis_refs"] == ["receipt:" + delivery["receipt_id"]]
    assert report["material"] == [{"ref": report["basis_refs"][0], "version": report["basis_refs"][0]}]
    assert report["assignment_ref"] == ref and "accepted_assessments" not in report
    [available] = events(result, "verification_report_available")
    assert available["primitive"] == "REPORT" and available["assignment_ref"] == ref
    assert available["goal_id"] == report["goal_id"] == goal["verification_goal_id"]
    assert assignment["budget"]["lease_ref"] not in budget.reservations
    assert budget.used[BudgetResource.LLM_CALL] == len(wire_exchanges) == 3


@pytest.mark.parametrize("mode", ["closing", "closing_rejected", "budget", "no_change"])
async def test_rejections_use_a_bounded_closing_round(tmp_path, monkeypatch, mode):
    requests = []
    unknown = {"status": "UNDETERMINED", "rationale": "No field evidence yet."}
    unsupported = {**unknown, "status": "SUPPORTED"}

    def handle(request):
        wire = json.loads(request.content)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        requests.append(payload["execution_phase"])
        if len(requests) == 4:
            [feedback] = list(sdk_feedback(messages).values())
            if mode == "no_change":
                assert feedback["status"] == "NO_CHANGE"
                return tools_reply("report", unknown)
            assert payload["available_tools"] == ["report"]
            assert payload["closing_reason"] == "EVALUATE_REJECTIONS_NO_PROGRESS"
            assert feedback["status"] == "REJECTED"
            assert "REPORT_EVIDENCE_BASIS_REQUIRED" in feedback["codes"]
            return tools_reply("report", unsupported if mode == "closing_rejected" else unknown)
        assert len(requests) < 4
        if mode == "no_change":
            graph = payload["context"].get("cognition_graph") or {}
            ref = next((node["ref"] for node in graph.get("nodes", ()) if node["kind"] == "claim"), "local:c")
            return tools_reply("submit_claims", {"claims": [{
                "ref": ref, "statement": "The interface has a relevant operational state.", **unknown,
            }]})
        return tools_reply("report", unsupported)

    errors = []

    def provider(request):
        try:
            return handle(request)
        except Exception as error:
            errors.append(error)
            raise

    quota = {BudgetResource.LLM_CALL: 5} if mode == "budget" else None
    result, _ = await run_independent_hva(tmp_path, monkeypatch, provider, quotas=quota)
    if errors:
        raise errors[0]
    [report] = events(result, "verification_report")
    updates = [row for row in events(result, "verification_action_result")
               if row["action_kind"] == "SUBMIT_CLAIMS"]
    if mode == "budget":
        assert requests == ["INVESTIGATION", "INVESTIGATION", "CLOSING"] and not report["agent_reported"]
        assert report["stop_reason"] == "BUDGET_EXCEEDED"
    elif mode == "closing_rejected":
        assert len(requests) == 4 and not report["agent_reported"]
        assert report["stop_reason"] == "EVALUATE_REJECTIONS_NO_PROGRESS"
    else:
        assert len(requests) == 4
        assert report["execution_outcome"] == ("PARTIAL" if mode == "closing" else "COMPLETED")
        assert report["conclusion"] == "UNDETERMINED"
    assert events(result, "verification_report_available")
    if mode == "closing":
        assert requests == ["INVESTIGATION"] * 3 + ["CLOSING"]
    if mode == "no_change":
        assert [row["outcome"] for row in updates] == ["COMMITTED", "NO_CHANGE", "NO_CHANGE"]
        assert all(row["rejections_after"] == 0 for row in updates)


@pytest.mark.usefixtures("named_reasoning_refs")
@pytest.mark.parametrize("mode", [
    "local", "mechanism", "invalid_sibling", "retry", "invalid_report",
    "critique", "joint", "joint_refutation", "condition_in_mechanism", "alternative_path",
    "batch_read", "batch_unknown", "multi_effect",
])
async def test_report_and_incremental_claims_use_authoritative_material(tmp_path, monkeypatch, mode):
    general = verifier = 0
    raw_ref = receipt = None
    captured = []
    mechanism = (
        "CE's configured import policy permits the selected prefix." if mode == "joint_refutation"
        else "CE's configured import policy rejects the selected prefix."
    )
    config = CONFIG
    if mode == "alternative_path":
        mechanism = "Import policy blocks every eligible path to the selected prefix."
        config = CONFIG.replace(
            " neighbor 192.0.2.6 route-map FROM-ISP in",
            " neighbor 192.0.2.6 route-map FROM-ISP in\n"
            " neighbor 192.0.2.8 route-map BACKUP in",
        ) + "route-map BACKUP permit 5\n"
    full = mode in {
        "mechanism", "joint", "joint_refutation", "condition_in_mechanism",
        "alternative_path", "multi_effect",
    }
    rejected = {
        "invalid_sibling": "EVIDENCE_NOT_FOUND", "retry": "VERIFICATION_PERSISTENCE_ERROR",
    }
    local = mode in {"condition_in_mechanism", "alternative_path"}
    outcome = (
        "REFUTED" if mode in {"critique", "joint_refutation"}
        else "PROVISIONAL" if local else "SUPPORTED"
    )
    faulted = False
    if mode == "retry":
        original = DiagnosisTrace.append

        def inject(self, kind, payload, **kwargs):
            nonlocal faulted
            if kind == "cognition_committed" and payload["producer"]["role"] == "diagnosis.verifier" and not faulted:
                faulted = True
                commit = kwargs["commit"]

                def fail(tx):
                    commit(tx)
                    raise OSError("synthetic checkpoint failure")

                kwargs["commit"] = fail
            return original(self, kind, payload, **kwargs)

        monkeypatch.setattr(DiagnosisTrace, "append", inject)

    def provider(request):
        nonlocal general, verifier, raw_ref, receipt
        wire = json.loads(request.content)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if "tools" not in wire:
            if mode == "multi_effect":
                symptoms = [
                    *SCOPING["goal"]["symptoms"],
                    {"symptom_id": "other", "description": "A second path is impaired."},
                ]
                return completion(content={**SCOPING, "goal": {"symptoms": symptoms}})
            return completion(content=SCOPING)
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            captured.append(wire)
            tools = {tool["function"]["name"]: tool["function"] for tool in wire["tools"]}
            assert not {"evaluate", "submit_verification_update"} & tools.keys()
            assert set(tools["report"]["parameters"]["properties"]) == {
                "status", "rationale", "basis_refs", "unresolved", "incomplete", "reviewed_report_refs",
            }
            assert payload["goal"]["proposition"] == (
                mechanism if full else "Check the configured import rule."
            )
            if mode == "multi_effect":
                assert [row["index"] for row in payload["reported_symptoms"]] == [0, 1]
            feedback = sdk_feedback(messages)
            if verifier == 1:
                window = next(row for row in payload["evidence_working_set"]
                              if "route-map FROM-ISP deny 5" in row["text"])
                receipt = "receipt:" + window["receipt_id"]
                if mode == "alternative_path":
                    assert "neighbor 192.0.2.8 route-map BACKUP in" in window["text"]
                    assert "route-map BACKUP permit 5" in window["text"]
            graph = payload["context"].get("cognition_graph") or {}
            claims = [row["ref"] for row in graph.get("nodes", ()) if row["kind"] == "claim"]
            update = {"claims": [{
                "ref": "local:binding", "statement": "The peer names FROM-ISP in its inbound policy.",
                "basis_refs": [receipt],
            }, {
                "ref": "local:sequence", "statement": "The relevant sequence has a deny action.",
                "basis_refs": [receipt],
            }]}
            if mode == "invalid_sibling" and verifier == 1:
                update["claims"].append({
                    "ref": "local:bad", "statement": "An undelivered fact.", "basis_refs": ["ev:missing"],
                })
            if mode in rejected and verifier == 2:
                assert not claims
                assert all(rejected[mode] in row.get("codes", ()) or row.get("code") == rejected[mode]
                           for row in feedback.values())
            if not claims:
                if mode == "batch_read":
                    return tools_reply("read_cli", {"request": {
                        "device": "CE", "command": "show interface brief", "purpose": "Inspect interfaces.",
                    }}, ("submit_claims", update))
                if mode == "batch_unknown" and verifier == 1:
                    return tools_reply("submit_claims", update, ("inspect_evidence", {
                        "request": {"operation": "inspect", "ref": "ev:unavailable"},
                    }))
                return tools_reply("submit_claims", update)
            if mode == "batch_unknown":
                assert feedback["call-0"]["status"] == "COMMITTED"
                assert feedback["call-1"]["evidence_access_feedback"]["code"] == "EVIDENCE_NOT_FOUND"
            if mode == "batch_read":
                assert feedback["call-0"]["status"] == "EXECUTED"
                assert feedback["call-1"]["status"] == "COMMITTED"
            if mode == "invalid_report" and verifier == 2:
                return tools_reply("report", {
                    "status": outcome, "basis_refs": ["ev:missing"],
                    "rationale": "A missing basis must be rejected.",
                })
            if mode == "invalid_report" and verifier == 3:
                assert "EVIDENCE_NOT_FOUND" in feedback["call-0"]["codes"]
            assert len(claims) == 2
            return tools_reply("report", {
                "status": outcome, "basis_refs": claims,
                "rationale": "The archived import policy bears on the assigned proposition.",
                "incomplete": local,
                "unresolved": ["Whether the secondary peer receives the selected prefix."] if local else [],
            })
        general += 1
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Obtain the configured import rule.",
            })
        if general == 2:
            raw_ref = next(row["capture_ref"] for row in payload["context_pack"]["evidence_catalog"]
                           if row["content_kind"] == "RAW_CAPTURE")
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:H", "mechanism": mechanism, "fault_targets": ["CE"],
                "rationale": "Compare the rule action with the reported route symptom.",
            }]})
        if general == 3:
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": "H"} if full else {
                    "mode": "premise", "question": "Check the configured import rule.",
                    "related_hypotheses": ["H"],
                },
                "targets": [{"device": "CE"}], "reference_cues": [raw_ref],
            })
        report = payload["feedback"]
        assert report["status"] == outcome and report["material_refs"] == [receipt]
        assert len(report["claim_versions"]) == 2
        return tools_reply("abstain", {"reason": "End the synthetic fixture."})

    result, store = await run_case(tmp_path, monkeypatch, provider, config=config)
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    assert verifier == (3 if mode in rejected or mode == "invalid_report" else 2)
    if mode == "retry":
        assert faulted
    [reported] = events(result, "verification_report")
    assert reported["agent_reported"] and reported["conclusion"] == outcome
    assert reported["execution_outcome"] == ("PARTIAL" if local else "COMPLETED")
    assert reported["coverage"] == ("FULL_MECHANISM" if full else "PREMISE_ONLY")
    assert len(reported["observation_refs"]) == 1
    assert len(reported["claims"]) == 2
    assert reported["material"] == [{"ref": receipt, "version": receipt}]
    assert reported["basis_refs"] == [row["ref"] for row in reported["claims"]]
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
    [committed] = [event for event in persisted if event["kind"] == "cognition_committed"
                   and event["payload"]["producer"]["role"] == "diagnosis.verifier"]
    assert {row["ref"] for row in committed["payload"]["claims"]} == set(reported["basis_refs"])
    report_sequence = next(i for i, row in enumerate(persisted) if row["kind"] == "verification_report")
    assert persisted.index(committed) < report_sequence
    if mode == "batch_read":
        read_sequence = next(i for i, row in enumerate(persisted) if row["kind"] == "verification_read")
        assert persisted.index(committed) < read_sequence < report_sequence
    (tmp_path / "verification-proof.json").write_text(json.dumps({
        "mock_sdk": captured, "authority": committed["payload"], "report": reported,
        "tool_results": events(result, "native_tool_batch"),
    }, ensure_ascii=False, indent=2))


@pytest.mark.usefixtures("named_reasoning_refs")
@pytest.mark.parametrize("allowed", [True, False])
async def test_hva_scope_expansion_preserves_case_authority(tmp_path, monkeypatch, allowed):
    verifier = 0
    selected = "ISP" if allowed else "UNAUTHORIZED"
    command = "show ip route"

    def provider(request):
        nonlocal verifier
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={**SCOPING, "seed_hints": ["CE", "ISP"]})
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        names = {tool["function"]["name"] for tool in wire["tools"]}
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            if verifier == 1:
                assert {"observe", "request_scope"} <= names
                assert {row["device"] for row in payload["exact_targets"]} == {"CE"}
                return tools_reply("request_scope", {
                    "devices": [selected], "rationale": "Check the relevant adjacent routing state.",
                })
            if verifier == 2:
                [feedback] = list(sdk_feedback(messages).values())
                assert feedback["status"] == ("GRANTED" if allowed else "REJECTED")
                assert {row["device"] for row in payload["exact_targets"]} == (
                    {"CE", "ISP"} if allowed else {"CE"}
                )
                return tools_reply("read_cli", {"request": {
                    "device": "ISP" if allowed else "CE", "command": command,
                    "purpose": "Check alternate route.",
                }})
            return tools_reply("report", {"status": "UNDETERMINED", "rationale": "Capture needs corroboration."})
        hypotheses = payload["context_pack"].get("epistemic_state", {}).get("hypotheses", ())
        if not hypotheses:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "Interface state contributes to the symptom.",
                "rationale": "Check interface and route availability.", "fault_targets": ["CE"],
            }]})
        if not payload.get("feedback"):
            return tools_reply("verify", {
                "target_hypotheses": [hypotheses[0]["version_ref"]],
                "question": "Which interface path is available?", "rationale": "Check a routing premise.",
            })
        assert payload["feedback"]["status"] == "UNDETERMINED"
        return tools_reply("abstain", {"reason": "The local premise needs corroboration."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"}, devices=("CE", "ISP"),
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert verifier == 3
    assert len(events(result, "verification_scope_extended")) == int(allowed)
    with store.transaction(write=False) as tx:
        [observation] = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert observation.request.args == {"command": command}
    assert observation.request.device == ("ISP" if allowed else "CE")
    assert budget.used.get(BudgetResource.SCOPE_PIVOT, 0) == int(allowed)


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.usefixtures("named_reasoning_refs")
async def test_comparison_handoff_keeps_source_identity(tmp_path, monkeypatch, swap):
    general = verifier = 0
    by_device = {}
    report_refs = ()
    gda_receipt = None
    proof = []
    cli = {"command": "show interface brief", "purpose": "Read the selected interfaces."}

    def provider(request):
        nonlocal general, verifier, report_refs, gda_receipt
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={
                **SCOPING, "seed_hints": ["CE", "ISP"],
            })
        payload = json.loads(wire["messages"][-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            (tmp_path / f"comparison-wire-{verifier}.json").write_text(json.dumps(wire))
            if verifier == 2:
                [reply] = list(sdk_feedback(wire["messages"]).values())
                assert reply["status"] == "REJECTED"
                assert "EVIDENCE_RECEIPT_NOT_DELIVERED" in reply["codes"]
                return tools_reply("report", {"status": None, "rationale": "The comparison remains unresolved."})
            windows = payload["evidence_working_set"]
            assert {window["device"] for window in windows} == {"CE", "ISP"}
            refs = ["receipt:" + window["receipt_id"] for window in windows]
            assert len(set(refs)) == 2
            assert len({window["slice_digest"] for window in windows}) == 1
            response = tools_reply("report", {
                "status": "SUPPORTED", "basis_refs": [gda_receipt, refs[1]] if swap else refs,
                "rationale": "Both device captures contain interface output.",
            })
            proof.append({"request": wire, "response": response.json()})
            return response
        general += 1
        if general <= 2:
            return tools_reply("read_cli", {"request": {**cli, "device": ("CE", "ISP")[general-1]}})
        if general <= 4:
            device = ("CE", "ISP")[general-3]
            row = next(item for item in material_index(payload["context_pack"])
                       if item["subject_key"].startswith(f"cli:{device}:"))
            by_device[device] = row
            return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": row["evidence_id"]}})
        if general == 5:
            gda_receipt = "receipt:" + payload["evidence_working_set"][0]["receipt_id"]
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The interface state affects the path.", "rationale": "Compare the captures.",
                "fault_targets": ["CE"],
            }]})
        if general == 6:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Do both device captures contain interface output?",
                        "related_hypotheses": payload["committed_hypothesis_refs"],
                    },
                    "targets": [{"device": "CE"}, {"device": "ISP"}],
                    "reference_cues": [row["capture_ref"] for row in by_device.values()],
                    "object_refs": [row["subject_key"] for row in by_device.values()],
                },
            )
        report_refs = tuple(payload["feedback"]["basis_refs"])
        return tools_reply("abstain", {"reason": "End the two-device fixture."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"), operations={"READ_CLI"},
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert verifier == (2 if swap else 1)
    with store.transaction(write=False) as tx:
        decisions = tx.diagnosis_events(result.case_id)
    [report] = [row["payload"] for row in decisions if row["kind"] == "verification_report"]
    if swap:
        assert not report_refs and not report.get("material")
    else:
        assert report_refs == tuple(report["basis_refs"])
        assert len(set(report["observation_refs"])) == len(report_refs) == 2
        (tmp_path / "comparison-proof.json").write_text(json.dumps({
            "mock_sdk": proof, "report": report,
        }, indent=2))


@pytest.mark.usefixtures("named_reasoning_refs")
async def test_local_claim_can_ground_a_separate_mechanism_report(tmp_path, monkeypatch):
    general = verifier = 0
    evidence = local_ref = None

    def provider(request):
        nonlocal general, verifier, evidence, local_ref
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            if verifier == 1:
                [window] = payload["evidence_working_set"]
                basis = "receipt:" + window["receipt_id"]
                return tools_reply("submit_claims", {
                    "claims": [{
                        "ref": "local:deny", "statement": "Sequence five has a deny action.",
                        "status": "SUPPORTED", "basis_refs": [basis],
                        "rationale": "The archive shows the action.",
                    }],
                })
            [claim] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                       if row["kind"] == "claim"]
            if verifier == 2:
                return tools_reply("relate", {"relations": [{
                    "source_ref": claim["ref"], "target_ref": "H", "relation": "GROUNDS",
                }]})
            if verifier == 4:
                assert payload["evidence_working_set"]
                assert claim["ref"] == local_ref
            else:
                assert not payload.get("evidence_working_set")
            return tools_reply("report", {
                "status": "SUPPORTED", "basis_refs": [claim["ref"]],
                "rationale": "The current configuration contains the cited deny action.",
            })
        general += 1
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Obtain the configured import policy.",
            })
        if general == 2:
            evidence = next(row["capture_ref"] for row in payload["context_pack"]["evidence_catalog"]
                            if row["content_kind"] == "RAW_CAPTURE")
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:H", "mechanism": "Sequence five applies a deny action.",
                "rationale": "The configured import policy may deny the route.", "fault_targets": ["CE"],
            }]})
        if general in {3, 4}:
            if general == 4:
                [local_ref] = payload["feedback"]["basis_refs"]
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Check the import policy on CE.",
                        "related_hypotheses": ["H"],
                    }
                    if general == 3
                    else {
                        "mode": "full_mechanism",
                        "hypothesis": "H",
                        "investigation_focus": "Check the import policy on CE.",
                    },
                    "targets": [{"device": "CE"}],
                    "reference_cues": [evidence],
                },
            )
        return tools_reply("abstain", {"reason": "The fixture ends after two separate updates."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert verifier == 4
    first, second = events(result, "verification_report")
    assert first["coverage"] == "PREMISE_ONLY" and second["coverage"] == "FULL_MECHANISM"
    assert first["basis_refs"] == second["basis_refs"] == [local_ref]
    assert first["conclusion"] == second["conclusion"] == "SUPPORTED"
    assert first["observation_refs"] == second["observation_refs"]
    assert first["material"] != second["material"]
    delivered = [row for row in events(result, "evidence_window_delivered")
                 if row["actor"].startswith("assignment:")]
    assert len({row["actor"] for row in delivered}) == len({row["receipt_id"] for row in delivered}) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1


@pytest.mark.parametrize("independent_review", [False, True])
@pytest.mark.usefixtures("named_reasoning_refs")
async def test_gda_claim_conflict_retains_both_versions(tmp_path, monkeypatch, independent_review):
    general = verifier = 0
    refs = {}
    captures = []
    hva_receipt = None
    statement = "FROM-ISP sequence five has a permit action."
    corrected = "FROM-ISP sequence five has a deny action."

    def config_ref(pack):
        return next(row["evidence_id"] for row in pack["evidence_catalog"]
                    if row["content_kind"] == "RAW_CAPTURE")

    def provider(request):
        nonlocal general, verifier, hva_receipt
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            [claim] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                       if row["kind"] == "claim"]
            assert claim["ref"] == refs["claim"] and claim["statement"] == statement
            first = verifier <= 2
            needle = "deny 5" if first else "permit 5"
            status = "REFUTED" if first else "SUPPORTED"
            if verifier % 2 == 1:
                [window] = payload["evidence_working_set"]
                assert needle in window["text"]
                hva_receipt = "receipt:" + window["receipt_id"]
                captures.append(window["observation_id"])
                return tools_reply("submit_claims", {"claims": [{
                    "ref": claim["ref"], "status": status, "basis_refs": [hva_receipt],
                    "rationale": f"The independently delivered configuration includes {needle}.",
                }]})
            assert not payload.get("evidence_working_set")
            return tools_reply("report", {
                "status": status, "basis_refs": [hva_receipt],
                "rationale": f"The independently delivered configuration includes {needle}.",
            })

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Collect the configured route policy.",
            })
        if general == 2:
            refs["original_evidence"] = config_ref(pack)
            return tools_reply("inspect_evidence", {"request": {
                "operation": "inspect", "ref": refs["original_evidence"],
            }})
        if general == 3:
            [window] = payload["evidence_working_set"]
            refs["gda_basis"] = "receipt:" + window["receipt_id"]
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The import decision affects the absent prefix.",
                "rationale": "Check the action applied to the prefix.", "fault_targets": ["CE"],
            }]})
        if general == 4:
            [refs["hypothesis"]] = payload["committed_hypothesis_refs"]
            return tools_reply("submit_claims", {
                "claims": [{
                    "ref": "local:claim", "statement": statement,
                    "status": "PROVISIONAL", "basis_refs": [refs["gda_basis"]],
                    "rationale": "A provisional interpretation to check independently.",
                }],
            })
        if general == 5:
            [claim] = [row for row in pack["cognition_graph"]["nodes"] if row["kind"] == "claim"]
            return tools_reply("relate", {"relations": [{
                "source_ref": claim["ref"], "target_ref": refs["hypothesis"], "relation": "GROUNDS",
            }]})
        if general > 5:
            step = general - 1
        else:
            step = general
        if step in {5, 8} and (step == 5 or independent_review):
            if step == 5:
                [claim] = [row for row in pack["cognition_graph"]["nodes"] if row["kind"] == "claim"]
                refs["claim"] = claim["ref"]
                target_evidence = refs["original_evidence"]
            else:
                target_evidence = next(row["evidence_id"] for row in pack["evidence_catalog"]
                                       if row["content_kind"] == "RAW_CAPTURE"
                                       and row["evidence_id"] != refs["original_evidence"])
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": statement,
                         "related_hypotheses": [refs["hypothesis"]]},
                "targets": [{"device": "CE"}],
                "reference_cues": [
                    row["capture_ref"] for row in pack["evidence_catalog"]
                    if row["evidence_id"] == target_evidence
                ],
            })
        if step == 6:
            assert payload["feedback"]["status"] == "REFUTED"
            [claim] = [row for row in pack["cognition_graph"]["nodes"] if row["kind"] == "claim"]
            assert claim["statement"] == statement
            assert {row["status"] for row in claim["evaluations"]} == {"PROVISIONAL", "REFUTED"}
            assert payload["context_pack"]["conclusion_readiness"][refs["hypothesis"]]["e_gate"] == (
                "REQUIRES_INDEPENDENT_HVA_REPORT"
            )
            if independent_review:
                assert "observe" in {row["function"]["name"] for row in wire["tools"]}
                fixture = tmp_path / "fake_docker_p4a1.py"
                fixture.write_text(fixture.read_text().replace(
                    "route-map FROM-ISP deny 5", "route-map FROM-ISP permit 5",
                ))
                return tools_reply("revise_hypothesis", {
                    "ref": refs["hypothesis"], "rationale": "Request a comparison capture next.",
                })
            return tools_reply("submit_claims", {"claims": [{
                "ref": refs["claim"], "statement": corrected,
                "status": "SUPPORTED", "basis_refs": [refs["gda_basis"]],
                "rationale": "Revise the original statement to match the configured action.",
            }]})
        if step == 7 and independent_review:
            return tools_reply("read_cli", {"request": {
                "device": "CE", "command": "show running-config bgpd",
                "purpose": "Collect a new capture for the disputed sequence.",
            }})
        return tools_reply("abstain", {"reason": "Need independent full mechanism verification."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-12:]
    assert (general, verifier) == ((10, 4) if independent_review else (8, 2))
    [claim] = [row for row in result.context_pack.cognition_graph["nodes"] if row["kind"] == "claim"]
    assert claim["statement"] == (statement if independent_review else corrected)
    assert claim["version"] == (1 if independent_review else 2)
    expected = {"PROVISIONAL", "REFUTED", "SUPPORTED"} if independent_review else {"SUPPORTED"}
    assert {row["status"] for row in claim["evaluations"]} == expected
    with store.transaction(write=False) as tx:
        history = tx.diagnosis_events(result.case_id)
    reports = [row["payload"] for row in history if row["kind"] == "verification_report"]
    assert [report["conclusion"] for report in reports] == (
        ["REFUTED", "SUPPORTED"] if independent_review else ["REFUTED"]
    )
    assert all(report["coverage"] == "PREMISE_ONLY" for report in reports)
    assert len(set(captures)) == len(reports)


@pytest.mark.parametrize("resource", ["MODEL_RAW_BYTES", "NETWORK_READ"])
@pytest.mark.usefixtures("named_reasoning_refs")
async def test_budget_exhaustion_keeps_applicable_material_and_reporting(tmp_path, monkeypatch, resource):
    from anthill.contracts.enums import BudgetResource

    general = verifier = 0
    evidence = receipt = None
    limit = {"MODEL_RAW_BYTES": 184, "NETWORK_READ": 1}[resource]

    def provider(request):
        nonlocal general, verifier, evidence, receipt
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            if verifier == 1:
                [window] = payload["evidence_working_set"]
                assert "deny 5" in window["text"]
                receipt = "receipt:" + window["receipt_id"]
                return tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
            assert payload["progress"]["remaining_budget"].get(resource, 0) == 0
            if resource == "MODEL_RAW_BYTES":
                assert not payload.get("evidence_working_set")
                assert not (payload.get("evidence_access_feedback") or {}).get("windows")
            elif resource == "NETWORK_READ":
                assert {"observe", "observe"}.isdisjoint(payload["available_tools"])
            return tools_reply("report", {
                "status": "SUPPORTED", "basis_refs": [receipt],
                "rationale": "The previously delivered configuration includes the deny rule.",
            })
        general += 1
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Collect the configured policy.",
            })
        if general == 2:
            evidence = next(row["capture_ref"] for row in payload["context_pack"]["evidence_catalog"]
                            if row["content_kind"] == "RAW_CAPTURE")
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The filtering action contributes to the symptom.",
                "rationale": "Check the configured action.", "fault_targets": ["CE"],
            }]})
        if general == 3:
            return tools_reply(
                "verify_open",
                {
                    "goal": {"mode": "premise", "question": "Does sequence five have deny action?",
                             "related_hypotheses": payload["committed_hypothesis_refs"]},
                    "targets": [{"device": "CE"}],
                    "reference_cues": [evidence],
                },
            )
        return tools_reply("abstain", {"reason": "End at the independently checked condition."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource(resource): limit},
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-12:]
    assert (general, verifier) == (4, 2), result.diagnosis_trace[-12:]
    [report] = events(result, "verification_report")
    assert report["agent_reported"] and report["conclusion"] == "SUPPORTED"
    assert report["basis_refs"] == [receipt]
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used.get(BudgetResource(resource), 0) == limit


@pytest.mark.usefixtures("named_reasoning_refs")
async def test_two_normalized_facts_need_no_duplicate_claims(tmp_path, monkeypatch):
    general = verifier = 0
    evidence_refs = ()
    peers = {
        "vrfName": "default", "totalPeers": 1, "displayedPeers": 1,
        "as": 65000, "routerId": "192.0.2.5",
        "peers": {"192.0.2.6": {"remoteAs": 65001, "state": "Established"}},
    }

    def provider(request):
        nonlocal general, verifier, evidence_refs
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={
                **SCOPING, "seed_hints": ["CE", "ISP"],
            })
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            facts = [row for row in payload["context"]["evidence_summary"] if row["evidence_id"] in evidence_refs]
            assert len(facts) == 2 and all(row["fact"]["peers"] for row in facts)
            assert not payload.get("evidence_access_feedback", {}).get("windows")
            return tools_reply("report", {
                "status": "SUPPORTED", "basis_refs": evidence_refs,
                "rationale": "Each authorized device summary shows a peer in Established state.",
            })
        general += 1
        if general <= 2:
            return tools_reply("read_network", {
                "device": ("CE", "ISP")[general - 1], "operation": "READ_BGP_PEER_STATUS",
                "scope": {"vrf": "default", "afi_safi": "ipv4"},
                "purpose": "Identify an established peer on each device.",
            })
        if general == 3:
            rows = [row for row in payload["context_pack"]["evidence_summary"] if row.get("fact", {}).get("peers")]
            assert len(rows) == 2
            evidence_refs = tuple(row["evidence_id"] for row in rows)
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "Failure of peering disrupts routing.",
                "rationale": "Compare the peer summaries.", "fault_targets": ["CE"],
            }]})
        if general == 4:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Do both device summaries show an established peer?",
                        "related_hypotheses": payload["committed_hypothesis_refs"],
                    },
                    "targets": [
                        {"device": name, "vrf": "default", "afi_safi": "ipv4"}
                        for name in ("CE", "ISP")
                    ],
                    "reference_cues": [row["observation_id"] for row in payload["context_pack"]["evidence_summary"]
                                       if row["evidence_id"] in evidence_refs],
                },
            )
        return tools_reply("abstain", {"reason": "The comparison answers the assigned local question."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"),
        operations={"READ_BGP_PEER_STATUS"}, bgp_summary=peers,
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-12:]
    assert (general, verifier) == (5, 1), result.diagnosis_trace[-12:]
    [report] = events(result, "verification_report")
    assert "claims" not in report
    assert report["conclusion"] == "SUPPORTED"
    assert set(report["basis_refs"]) == set(evidence_refs)
    assert len(report["observation_refs"]) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2


async def test_verifier_keeps_valid_observation_with_invalid_archive_sibling(tmp_path, monkeypatch):
    requests = []

    def provider(request):
        wire = json.loads(request.content)
        requests.append(wire)
        if len(requests) == 1:
            return tools_reply("look", {"request": {"operation": "read"}}, ("observe", CLI))
        return tools_reply("report", {
            "status": "UNDETERMINED",
            "rationale": "The local observation leaves the proposition unresolved.",
        })

    result, store = await run_independent_hva(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    receipts = sdk_feedback(requests[1]["messages"])
    assert receipts["call-0"]["code"] == "INVALID_TOOL_ARGUMENTS"
    assert receipts["call-1"]["status"] != "REJECTED"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        assert any(row["kind"] == "verification_report" and row["payload"]["agent_reported"]
                   for row in tx.diagnosis_events(result.case_id))
