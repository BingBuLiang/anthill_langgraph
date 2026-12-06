"""Exercise the P2-C function contract through the SDK, Case, and SQLite."""

import json
from pathlib import Path

import pytest
from test_runtime_p01 import CONFIG, SCOPING, completion, events, run_case, tools_reply
from test_runtime_p2a import CLI, HYPOTHESIS, verification_report

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.orchestration.verification_runner import _VerificationAssignmentSession
from anthill.contracts.enums import BudgetResource, CaseStatus, ObservationStatus
from anthill.diagnosis.general_diagnosis.native_tools import bind_diagnosis_action
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisStop, GeneralDiagnosisAgent


def prepare_independent_hva(monkeypatch, reasoning, verification, *, cli_reads=()):
    interpret = VerificationCaseApplication._interpret

    async def interpret_without_model(self, *args, **kwargs):
        return await interpret(self, *args, **{**kwargs, "model": None})

    async def submit_fixed_goal(
        self, *, context_pack, decision_input, review_reasoning, review_native_action,
        read_cli, verify_hypothesis, required_stop, **kwargs,
    ):
        for revision, request in enumerate(cli_reads):
            decision_input(context_pack())
            action = bind_diagnosis_action("read_cli", {"request": request})
            issue = review_native_action(action, revision, required_stop(), ("seed", f"read-{revision}"))
            assert issue is None, issue
            await read_cli(action.request)
        revision = len(cli_reads)
        decision_input(context_pack())
        delta = bind_diagnosis_action("submit_reasoning_update", reasoning)
        refs, issue = review_reasoning(delta, revision, required_stop(), ("seed", "reasoning"), False)
        assert issue is None, issue
        decision_input(context_pack())
        action = bind_diagnosis_action("verify_open", verification(refs))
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
            "cli_reads": [{key: CLI[key] for key in ("device", "command")}],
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
    [reasoning, goal] = events(result, "diagnosis_turn")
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
    [committed] = [row for row in persisted if row["kind"] == "verification_assessment_committed"]
    [record] = committed["epistemic_commit"]["records"]
    [report] = [row["payload"] for row in persisted if row["kind"] == "verification_report"]
    assert report["agent_reported"] and report["execution_outcome"] == "COMPLETED"
    assert report["accepted_assessments"] == [record]
    assert record["proposal"]["assessment"] == "SUPPORTED"
    assert report["reported_assessment_refs"] == [record["assessment_id"]]
    assert record["assignment_ref"] == report["assignment_ref"] == ref
    [available] = events(result, "verification_report_available")
    assert available["primitive"] == "REPORT" and available["assignment_ref"] == ref
    assert available["goal_id"] == report["goal_id"] == goal["verification_goal_id"]
    assert assignment["budget"]["lease_ref"] not in budget.reservations
    assert budget.used[BudgetResource.LLM_CALL] == len(wire_exchanges) == 3


@pytest.mark.parametrize("mode", ["closing", "closing_rejected", "budget", "no_change"])
async def test_rejections_use_a_bounded_closing_round(tmp_path, monkeypatch, mode):
    requests = []
    assessment = {"judgment": "UNDETERMINED", "rationale": "No field evidence yet."}
    unsupported = {**assessment, "judgment": "SUPPORTED"}

    def provider(request):
        wire = json.loads(request.content)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        requests.append(payload["execution_phase"])
        if len(requests) == 4:
            [feedback] = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            if mode == "no_change":
                assert feedback["status"] == "NO_CHANGE"
                return tools_reply("report", {})
            assert payload["available_tools"] == ["report", "submit_verification_update"]
            assert payload["closing_reason"] == "EVALUATE_REJECTIONS_NO_PROGRESS"
            assert feedback["status"] == "REJECTED"
            assert feedback["field_path"] == "assessments[0].basis_refs"
            proposed = unsupported if mode == "closing_rejected" else assessment
            return tools_reply("report", {}, ("submit_verification_update", {"assessments": [proposed]}))
        assert len(requests) < 4
        proposed = assessment if mode == "no_change" else unsupported
        return tools_reply("submit_verification_update", {"assessments": [proposed]})

    quota = {BudgetResource.LLM_CALL: 5} if mode == "budget" else None
    result, _ = await run_independent_hva(tmp_path, monkeypatch, provider, quotas=quota)
    [report] = events(result, "verification_report")
    updates = [row for row in events(result, "verification_action_result")
               if row["action_kind"] == "SUBMIT_VERIFICATION_UPDATE"]
    if mode == "budget":
        assert len(requests) == 3 and not report["agent_reported"]
        assert report["stop_reason"] == "BUDGET_EXCEEDED"
    elif mode == "closing_rejected":
        assert len(requests) == 4 and not report["agent_reported"]
        assert report["stop_reason"] == "EVALUATE_REJECTIONS_NO_PROGRESS"
    else:
        assert len(requests) == 4 and report["execution_outcome"] == "COMPLETED"
        assert len(report["reported_assessment_refs"]) == 1
    assert events(result, "verification_report_available")
    if mode == "closing":
        assert requests == ["INVESTIGATION"] * 3 + ["CLOSING"]
    if mode == "no_change":
        assert [row["outcome"] for row in updates] == ["COMMITTED", "NO_CHANGE", "NO_CHANGE"]
        assert all(row["rejections_after"] == 0 for row in updates)


@pytest.mark.parametrize("mode", ["empty", "multiple", "withdrawn", "stale"])
async def test_report_omission_never_selects_an_ambiguous_assessment(tmp_path, monkeypatch, mode):
    assessment = {"judgment": "UNDETERMINED", "rationale": "The relevant state is unknown."}
    stale = False
    if mode == "stale":
        original = _VerificationAssignmentSession.observation_is_fresh
        monkeypatch.setattr(_VerificationAssignmentSession, "observation_is_fresh",
                            lambda self, row, now=None: not stale and original(self, row, now))

    def provider(request):
        nonlocal stale
        payload = json.loads(json.loads(request.content)["messages"][-1]["content"])
        records = payload["progress"]["admitted_assessments"]
        if mode == "stale":
            if records:
                stale = True
                return tools_reply("report", {})
            if windows := payload.get("evidence_working_set"):
                [window] = windows
                return tools_reply("submit_verification_update", {"assessments": [{
                    "judgment": "SUPPORTED", "rationale": "The capture lists eth0.",
                    "basis_refs": [{"source": window["observation_id"], "quote": "eth0"}],
                }]})
            if observations := payload["context"].get("observation_summary"):
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "read", "observation_ids": [observations[0]["observation_id"]],
                    "stream": "stdout", "byte_range": [0, 24],
                }})
            return tools_reply("read_cli", {"request": CLI})
        update = {"assessments": [assessment]}
        if mode == "multiple":
            update["conditions"] = [{
                "ref": "local:state", "statement": "The interface is operational.", "role": "NECESSARY",
            }]
            update["assessments"] = [assessment, {**assessment, "subject": "local:state"}]
        if mode == "withdrawn":
            if not records:
                return tools_reply("submit_verification_update", update)
            update = {"retract_refs": [records[0]["assessment_id"]]}
        report = {"assessment_refs": []} if mode == "empty" else {}
        return tools_reply("submit_verification_update", update, ("report", report))

    result, _ = await run_independent_hva(tmp_path, monkeypatch, provider)
    [report] = events(result, "verification_report")
    assert report["agent_reported"] and report["execution_outcome"] != "COMPLETED"
    assert not report["reported_assessment_refs"]
    assert len(report["accepted_assessments"]) == (1 if mode in {"empty", "stale"} else 2)
    if mode == "stale":
        assert not report["current_assessment_refs"]


@pytest.mark.usefixtures("named_reasoning_refs")
@pytest.mark.parametrize("mode", [
    "local", "mechanism", "invalid_sibling", "retry", "invalid_report",
    "critique", "joint", "joint_refutation", "condition_in_mechanism", "alternative_path",
    "batch_read", "batch_unknown", "multi_effect",
])
async def test_reference_only_report_and_authoritative_update(tmp_path, monkeypatch, mode):
    general = verifier = 0
    evidence = None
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
        "mechanism",
        "joint",
        "joint_refutation",
        "condition_in_mechanism",
        "alternative_path",
        "multi_effect",
    }
    if mode == "retry":
        original = DiagnosisTrace.append
        faulted = False

        def inject(self, kind, payload, **kwargs):
            nonlocal faulted
            if kind == "verification_assessment_committed" and not faulted:
                faulted = True
                commit = kwargs["commit"]

                def fail(tx):
                    commit(tx)
                    raise OSError("synthetic checkpoint failure")

                kwargs["commit"] = fail
            return original(self, kind, payload, **kwargs)

        monkeypatch.setattr(DiagnosisTrace, "append", inject)

    def provider(request):
        nonlocal general, verifier, evidence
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
            (tmp_path / f"wire-{verifier}.json").write_text(json.dumps(wire))
            tools = {tool["function"]["name"]: tool["function"] for tool in wire["tools"]}
            assert "evaluate" not in tools
            assert set(tools["report"]["parameters"]["properties"]) == {
                "assessment_refs", "summary", "stop_intent",
            }
            schema = json.dumps(
                tools["submit_verification_update"]["parameters"], separators=(",", ":"), ensure_ascii=False,
            )
            assert len(schema.encode()) <= 6144
            goal = payload["goal"]
            assert goal["proposition"] == (mechanism if full else "Check the configured import rule.")
            receipts = [row for row in messages if row["role"] == "tool"]
            if mode == "batch_read" and verifier == 2:
                batch = {row["tool_call_id"]: json.loads(row["content"]) for row in receipts}
                assert batch["call-0"]["status"] == "EXECUTED"
                assert batch["call-1"]["status"] == "COMMITTED"
                return tools_reply("report", {
                    "assessment_refs": [batch["call-1"]["refs"]["local:answer"]],
                })
            if mode == "batch_unknown" and verifier == 2:
                results = [json.loads(row["content"]) for row in receipts]
                assert len(results) == 2
                assert {row["code"] for row in results} == {"VERIFICATION_BATCH_READ_NOT_AUTHORIZED"}
                assert not payload["progress"]["admitted_assessments"]
            if verifier == 1:
                window = next(row for row in payload["evidence_working_set"]
                              if "route-map FROM-ISP deny 5" in row["text"])
                evidence = {"source": window["observation_id"], "quote": window["text"]}
            update = {"assessments": [{
                "ref": "local:answer", "judgment": "SUPPORTED",
                "basis_refs": [evidence], "rationale": "Sequence five has a deny action.",
            }]}
            selectors = tools["submit_verification_update"]["parameters"]["$defs"][
                "VerificationJudgment"
            ]["properties"]
            assert ("target_symptom_indices" in selectors) == (mode == "multi_effect")
            if mode == "multi_effect":
                assert [row["index"] for row in payload["reported_symptoms"]] == [0, 1]
                update["assessments"][0].update(
                    claims_causal_effect=True, target_symptom_indices=[1]
                )
            if mode in {"critique", "condition_in_mechanism"}:
                update["conditions"] = [{
                    "ref": "local:condition", "statement": "Sequence five is configured to permit.",
                    "role": "NECESSARY",
                }]
                update["assessments"][0].update(
                    subject="local:condition", judgment="REFUTED",
                )
            if mode == "critique":
                update["leads"] = [{
                    "ref": "local:critique", "statement": "The assumed permit action is absent.",
                    "basis_refs": ["local:answer"], "goal_critique": "GOAL_PREMISE_INVALID",
                }]
            if mode == "alternative_path":
                assert "neighbor 192.0.2.8 route-map BACKUP in" in window["text"]
                assert "route-map BACKUP permit 5" in window["text"]
                update["conditions"] = [{
                    "ref": "local:backup", "role": "COUNTEREXAMPLE",
                    "statement": "The secondary peer actually receives the selected prefix.",
                }]
                update["assessments"][0].update(
                    judgment="PROVISIONAL",
                    rationale="The primary filter denies the prefix. Backup permits it in configuration, "
                              "so operational advertisement on the secondary session remains material.",
                )
            if mode in {"joint", "joint_refutation"}:
                update["claims"] = [
                    {"ref": "local:binding", "statement": "The peer names FROM-ISP.",
                     "target_objects": ["CE"], "basis_refs": [evidence]},
                    {"ref": "local:sequence", "statement": "Sequence five applies a deny action.",
                     "target_objects": ["CE"], "basis_refs": [evidence]},
                ]
                update["assessments"][0]["basis_refs"] = ["local:binding", "local:sequence"]
                if mode == "joint_refutation":
                    update["assessments"][0].update(
                        judgment="REFUTED",
                        premise_conflict={
                            "invalidated_ref": goal["hypothesis_refs"][0],
                            "conflict_evidence_refs": ["local:binding", "local:sequence"],
                        },
                    )
            if mode == "invalid_sibling" and verifier == 1:
                update["claims"] = [{
                    "ref": "local:bad", "statement": "Undelivered evidence", "basis_refs": ["ev:missing"],
                }]
            if mode in {"invalid_sibling", "retry", "invalid_report"} and verifier == 2:
                feedback = {row["tool_call_id"]: json.loads(row["content"]) for row in receipts}
                if mode == "invalid_report":
                    assert feedback["call-0"]["status"] == "REJECTED"
                    assert feedback["call-1"]["status"] == "COMMITTED"
                    assert len(payload["progress"]["admitted_assessments"]) == 1
                else:
                    assert feedback["call-0"]["status"] == "SKIPPED"
                    assert feedback["call-1"]["status"] == "REJECTED"
                    assert not payload["progress"]["admitted_assessments"]
            refs = ["assess:missing"] if mode == "invalid_report" and verifier == 1 else ["local:answer"]
            report = {"assessment_refs": refs, "summary": "Configured rule checked."}
            if mode == "critique":
                report["stop_intent"] = "GOAL_PREMISE_INVALID"
            elif mode == "alternative_path":
                report["stop_intent"] = "PARTIAL"
            if mode == "batch_read":
                reply = tools_reply("read_cli", {"request": {
                    "device": "CE", "command": "show interface brief",
                    "purpose": "Independently collect interface state for the diagnosis.",
                }}, ("submit_verification_update", update))
            elif mode == "batch_unknown" and verifier == 1:
                reply = tools_reply("submit_verification_update", update, ("inspect_evidence", {
                    "request": {"operation": "inspect", "ref": "ev:unavailable"},
                }))
            else:
                reply = tools_reply("report", report, ("submit_verification_update", update))
            captured.append({
                "request_bytes": len(request.content), "update_parameters_bytes": len(schema.encode()),
                "request": wire, "response": reply.json(),
            })
            return reply
        general += 1
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Obtain the configured import rule.",
            })
        if general == 2:
            evidence = next(row["evidence_id"] for row in payload["context_pack"]["evidence_summary"]
                            if row.get("fact", {}).get("kind") == "raw_cli")
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:H", "mechanism": mechanism, "fault_targets": ["CE"],
                "rationale": "Compare the rule action with the reported route symptom.",
            }]})
        if general == 3:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "full_mechanism",
                        "hypothesis": "H",
                        "investigation_focus": "Check the configured import rule.",
                    }
                    if full
                    else {
                        "mode": "premise",
                        "question": "Check the configured import rule.",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [{"device": "CE"}],
                    "evidence_refs": [evidence],
                },
            )
        if mode == "critique":
            report = payload["feedback"]
            [critique] = report["goal_critiques"]
            assert critique["goal_id"] == report["goal_id"]
            assert critique["kind"] == "GOAL_PREMISE_INVALID"
            assert critique["ref"] in report["cognition_refs"]
            assert critique["statement"] == "The assumed permit action is absent."
        return tools_reply("abstain", {"reason": "End the synthetic fixture."})

    result, store = await run_case(tmp_path, monkeypatch, provider, config=config)
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    expect_calls = 2 if mode in {
        "invalid_sibling", "retry", "invalid_report", "batch_read", "batch_unknown",
    } else 1
    assert verifier == expect_calls, result.diagnosis_trace[-14:]
    [reported] = events(result, "verification_report")
    assert reported["agent_reported"] is True
    partial = mode in {"condition_in_mechanism", "alternative_path"}
    assert reported["execution_outcome"] == ("PARTIAL" if partial else "COMPLETED")
    [ref] = reported["reported_assessment_refs"]
    [record] = reported["accepted_assessments"]
    assert record["argument"].get("causal_effect_ref") == (
        result.context_pack.diagnosis_goal.symptoms[1].symptom_id
        if mode == "multi_effect"
        else None
    )
    assert ref == record["assessment_id"]
    expected = "FULL_MECHANISM" if full and mode != "condition_in_mechanism" else "PREMISE_ONLY"
    assert record["argument"]["coverage"] == expected
    assert len(record["argument"]["observation_refs"]) == 1
    if mode == "critique":
        assert reported["stop_reason"] == "GOAL_PREMISE_INVALID"
        assert reported["agent_assessment"]["status"] is None
    if mode == "condition_in_mechanism":
        assert record["argument"]["subject_ref"].startswith("condition:")
    if mode == "alternative_path":
        assert reported["agent_assessment"]["status"] == "PROVISIONAL"
        assert "The secondary peer actually receives the selected prefix." in reported["unresolved_conditions"]
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
    [committed] = [event for event in persisted if event["kind"] == "verification_assessment_committed"]
    assert committed["epistemic_commit"]["records"] == [record]
    if mode in {"joint", "joint_refutation"}:
        claims = committed["epistemic_commit"]["cognition"]
        basis = [row["ref"] for row in claims]
        assert record["argument"]["basis_refs"] == basis
        graph = events(result, "diagnosis_stopped")[-1]["explanation_graph"]
        relation = "REFUTES" if mode == "joint_refutation" else "SUPPORTS"
        [edge] = [row for row in graph["edges"] if row["source"] == ref and row["kind"] == relation]
        assert edge["target"] == "H"
        assert edge["basis_refs"] == basis
        if mode == "joint_refutation":
            [hypothesis] = [row for row in graph["nodes"] if row["id"] == "H"]
            assert hypothesis["payload"]["epistemic_conflict"] == "CONTESTED"
    report_sequence = next(i for i, row in enumerate(persisted) if row["kind"] == "verification_report")
    assert persisted.index(committed) < report_sequence
    if mode == "batch_read":
        read_sequence = next(i for i, row in enumerate(persisted) if row["kind"] == "verification_read")
        assert persisted.index(committed) < read_sequence < report_sequence
    Path(tmp_path / "verification-proof.json").write_text(json.dumps({
        "mock_sdk": captured,
        "authority": committed["epistemic_commit"], "report": reported,
        "tool_results": events(result, "native_tool_batch"),
    }, ensure_ascii=False, indent=2))


@pytest.mark.usefixtures("named_reasoning_refs")
@pytest.mark.parametrize("allowed", [True, False])
async def test_supplemental_cli_requires_an_approved_exact_command(tmp_path, monkeypatch, allowed):
    general = verifier = 0
    exact = "show interface brief"
    extra = "show ip route"
    device = "CE" if allowed else "OTHER"

    def provider(request):
        nonlocal general, verifier
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            names = {tool["function"]["name"] for tool in wire["tools"]}
            assert "request_verification_read" in names
            if verifier == 1:
                assert {item["args"]["command"] for item in payload["executable_read_targets"]["READ_CLI"]} == {exact}
                return tools_reply("request_verification_read", {
                    "read": {"device": device, "command": extra},
                    "reason": "Check whether an alternative route is configured.",
                })
            if verifier == 2:
                [feedback] = [json.loads(msg["content"]) for msg in wire["messages"] if msg["role"] == "tool"]
                assert feedback["status"] == ("GRANTED" if allowed else "REJECTED")
                if allowed:
                    assert {item["args"]["command"] for item in payload["executable_read_targets"]["READ_CLI"]} == {exact, extra}
                    return tools_reply("read_cli", {"request": {
                        "device": device, "command": extra, "purpose": "Check alternate route.",
                    }})
            return tools_reply("report", {"summary": "The mechanism needs further checks.", "stop_intent": "PARTIAL"})
        general += 1
        if general == 1:
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:H", "mechanism": "The interface state contributes to the symptom.",
                "rationale": "Check interface and route availability.",
            }]})
        if general == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Which interfaces and routes are available?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [{"device": "CE", "interface": "eth1"}],
                    "cli_reads": [{"device": "CE", "command": exact}],
                },
            )
        return tools_reply("abstain", {"reason": "This test stops after the scoped verification."})

    result, store = await run_case(tmp_path, monkeypatch, provider, operations={"READ_CLI"})
    assert result.status is CaseStatus.ABSTAINED
    assert verifier == (3 if allowed else 2)
    assert len(events(result, "verification_read_granted")) == int(allowed)
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
    assert len(observations) == int(allowed)
    if allowed:
        assert observations[0].request.args == {"command": extra}


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.usefixtures("named_reasoning_refs")
async def test_comparison_handoff_keeps_source_identity(tmp_path, monkeypatch, swap):
    general = verifier = 0
    by_device = {}
    assessment_refs = ()
    proof = []
    cli = {"command": "show interface brief", "purpose": "Read the selected interfaces."}

    def provider(request):
        nonlocal general, verifier, assessment_refs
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
                [reply] = [
                    json.loads(message["content"]) for message in wire["messages"]
                    if message["role"] == "tool"
                ]
                assert reply["status"] == "REJECTED"
                assert "CLAIM_OBJECT_NOT_GROUNDED" in reply["codes"]
                return tools_reply("report", {"summary": "The comparison remains unresolved."})
            windows = payload["evidence_working_set"]
            assert {window["device"] for window in windows} == {"CE", "ISP"}
            quotes = {
                window["device"]: {"source": window["observation_id"], "quote": window["text"]}
                for window in windows
            }
            assert len({window["receipt_id"] for window in windows}) == 2
            assert len({window["slice_digest"] for window in windows}) == 1
            claims = [
                {
                    "ref": f"local:{device}", "statement": f"An interface summary was captured from {device}.",
                    "target_objects": [row["subject_key"]],
                    "basis_refs": [quotes["ISP" if swap and device == "CE" else device]],
                }
                for device, row in by_device.items()
            ]
            args = {"claims": claims, "assessments": [{
                "ref": "local:comparison",
                "judgment": "SUPPORTED", "basis_refs": ["local:CE", "local:ISP"],
                "rationale": "The respective device captures both contain interface output.",
            }]}
            response = tools_reply("submit_verification_update", args) if swap else tools_reply(
                "submit_verification_update", args, ("report", {"assessment_refs": ["local:comparison"]}),
            )
            proof.append({"request": wire, "response": response.json()})
            return response
        general += 1
        if general <= 2:
            return tools_reply("read_cli", {"request": {**cli, "device": ("CE", "ISP")[general-1]}})
        if general <= 4:
            device = ("CE", "ISP")[general-3]
            row = next(item for item in payload["context_pack"]["evidence_summary"]
                       if item["subject_key"].startswith(f"cli:{device}:"))
            by_device[device] = row
            return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": row["evidence_id"]}})
        if general == 5:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Do both device captures contain interface output?",
                    },
                    "targets": [{"device": "CE"}, {"device": "ISP"}],
                    "evidence_refs": [row["evidence_id"] for row in by_device.values()],
                    "object_refs": [row["subject_key"] for row in by_device.values()],
                },
            )
        assessment_refs = tuple(payload["feedback"].get("current_assessment_refs", ()))
        return tools_reply("abstain", {"reason": "End the two-device fixture."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"), operations={"READ_CLI"},
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert verifier == (2 if swap else 1)
    with store.transaction(write=False) as tx:
        decisions = tx.diagnosis_events(result.case_id)
    checkpoints = [row["epistemic_commit"] for row in decisions
                   if row["kind"] == "verification_assessment_committed"]
    if swap:
        assert not checkpoints
        assert not assessment_refs
    else:
        [committed] = checkpoints
        [assessment] = committed["records"]
        assert assessment_refs == (assessment["assessment_id"],)
        assert len(assessment["argument"]["observation_refs"]) == 2
        assert len(assessment["argument"]["basis_refs"]) == 2
        (tmp_path / "comparison-proof.json").write_text(json.dumps({
            "mock_sdk": proof, "authority": committed,
        }, indent=2))


@pytest.mark.usefixtures("named_reasoning_refs")
async def test_local_assessment_can_ground_a_separate_mechanism_update(tmp_path, monkeypatch):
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
                basis = {"source": window["observation_id"], "quote": window["text"]}
            else:
                candidates = payload["context"]["authorized_investigation"]["reusable_local_assessments"]
                assert local_ref in {row["ref"] for row in candidates}
                basis = local_ref
            return tools_reply("submit_verification_update", {"assessments": [{
                "ref": "local:a",
                "judgment": "SUPPORTED", "basis_refs": [basis],
                "rationale": "The current configuration contains the cited deny action.",
            }]}, ("report", {"assessment_refs": ["local:a"]}))
        general += 1
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Obtain the configured import policy.",
            })
        if general == 2:
            evidence = next(row["evidence_id"] for row in payload["context_pack"]["evidence_summary"]
                            if row.get("fact", {}).get("kind") == "raw_cli")
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:H", "mechanism": "Sequence five applies a deny action.",
                "rationale": "The configured import policy may deny the route.", "fault_targets": ["CE"],
            }]})
        if general in {3, 4}:
            if general == 4:
                [local_ref] = payload["feedback"]["current_assessment_refs"]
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
                    "evidence_refs": [evidence],
                },
            )
        return tools_reply("abstain", {"reason": "The fixture ends after two separate updates."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert verifier == 2
    first, second = events(result, "verification_report")
    [local] = first["accepted_assessments"]
    [full] = second["accepted_assessments"]
    assert full["argument"]["coverage"] == "FULL_MECHANISM"
    assert full["argument"]["basis_refs"] == [local["assessment_id"]]
    assert full["argument"]["observation_refs"] == local["argument"]["observation_refs"]
    delivered = [row for row in events(result, "evidence_window_delivered")
                 if row["actor"].startswith("assignment:")]
    assert len({row["actor"] for row in delivered}) == len({row["receipt_id"] for row in delivered}) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1


@pytest.mark.parametrize("independent_review", [False, True])
@pytest.mark.usefixtures("named_reasoning_refs")
async def test_gda_claim_conflict_retains_both_versions(tmp_path, monkeypatch, independent_review):
    general = verifier = 0
    evidence = source = dispute_ref = None
    prior_statement = "FROM-ISP sequence five has a permit action."
    current_statement = "FROM-ISP sequence five has a deny action."
    mechanism = "The import decision affects the absent prefix."

    def provider(request):
        nonlocal general, verifier, evidence, source, dispute_ref
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            [claim] = payload["candidate_interpretations"]
            assert claim["ref"] == "claim"
            assert claim["claim_text"] == prior_statement
            [window] = payload["evidence_working_set"]
            if verifier == 2:
                assert independent_review and "permit 5" in window["text"]
                candidates = payload["context"]["authorized_investigation"]["reusable_local_assessments"]
                assert {"ref": dispute_ref, "statement": prior_statement,
                        "judgment": "REFUTED", "contested_subject": "claim"} in candidates
                return tools_reply(
                    "submit_verification_update",
                    {
                        "assessments": [
                            {
                                "ref": "local:review",
                                "subject": claim["ref"],
                                "judgment": "SUPPORTED",
                                "basis_refs": [
                                    {"source": window["observation_id"], "quote": window["text"]}
                                ],
                                "rationale": "The new capture shows permit.",
                                "reviewed_conflict_refs": [dispute_ref],
                            }
                        ]
                    },
                    ("report", {"assessment_refs": ["local:review"]}),
                )
            assert "deny 5" in window["text"]
            return tools_reply(
                "submit_verification_update",
                {
                    "assessments": [
                        {
                            "ref": "local:refutation",
                            "subject": claim["ref"],
                            "judgment": "REFUTED",
                            "basis_refs": [
                                {"source": window["observation_id"], "quote": window["text"]}
                            ],
                            "rationale": current_statement,
                            "premise_conflict": {
                                "invalidated_ref": claim["ref"],
                                "conflict_evidence_refs": [
                                    {"source": window["observation_id"], "quote": window["text"]}
                                ],
                            },
                        }
                    ]
                },
                ("report", {"assessment_refs": ["local:refutation"]}),
            )

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                "purpose": "Collect the configured route policy.",
            })
        if general == 2:
            source = next(row for row in pack["evidence_summary"] if row.get("fact", {}).get("kind") == "raw_cli")
            evidence = source["evidence_id"]
            return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": evidence}})
        if general == 3:
            return tools_reply("submit_reasoning_update", {
                "hypotheses": [{
                    "ref": "local:H", "mechanism": mechanism,
                    "rationale": "Check the action applied to the prefix.", "fault_targets": ["CE"],
                    "basis_refs": ["local:claim"],
                }],
                "interpretations": [{
                    "ref": "local:claim", "statement": prior_statement, "basis_refs": [evidence],
                    "hypothesis_refs": ["local:H"], "target_objects": ["CE"],
                }],
            })
        if general == 4:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Which action is set on FROM-ISP sequence five?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [{"device": "CE"}],
                    "evidence_refs": [evidence],
                },
            )
        if general == 5:
            report = payload["feedback"]
            [assessment] = report["accepted_assessments"]
            assert assessment["argument"]["subject_ref"] == "claim"
            assert assessment["proposal"]["assessment"] == "REFUTED"
            [claim] = [node for node in pack["reasoning_graph"]["nodes"] if node["id"] == "claim"]
            assert claim["label"] == prior_statement
            assert claim["payload"]["epistemic_conflict"] == "CONTESTED"
            assert payload["decision_input"]["conclusion_readiness"]["H"]["e_gate"] == "CONTESTED"
            if independent_review:
                dispute_ref = assessment["assessment_id"]
                fixture = tmp_path / "fake_docker_p4a1.py"
                fixture.write_text(fixture.read_text().replace("route-map FROM-ISP deny 5",
                                                                "route-map FROM-ISP permit 5"))
                return tools_reply("read_cli", {"request": {
                    "device": "CE", "command": "show running-config bgpd",
                    "purpose": "Collect a new capture for the disputed sequence.",
                }})
            return tools_reply("submit_reasoning_update", {
                "interpretations": [{
                    "ref": "claim", "statement": current_statement, "basis_refs": [evidence],
                    "hypothesis_refs": ["H"], "target_objects": ["CE"],
                }],
            })
        if independent_review and general == 6:
            updated = next(row["evidence_id"] for row in pack["evidence_summary"]
                           if row.get("fact", {}).get("kind") == "raw_cli"
                           and row["evidence_id"] != evidence)
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Recheck the disputed rule with an independent capture.",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [{"device": "CE"}],
                    "evidence_refs": [updated],
                },
            )
        assert payload["decision_input"]["conclusion_readiness"]["H"]["e_gate"] == "REQUIRES_CITED_HVA_SUPPORT"
        return tools_reply("abstain", {"reason": "Need new independent mechanism verification."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-12:]
    assert (general, verifier) == ((7, 2) if independent_review else (6, 1)), result.diagnosis_trace[-12:]
    graph = events(result, "diagnosis_stopped")[0]["explanation_graph"]
    versions = [node for node in graph["nodes"] if node["kind"] == "candidate_interpretation_revision"]
    statements = {prior_statement} if independent_review else {prior_statement, current_statement}
    assert {node["label"] for node in versions} == statements
    with store.transaction(write=False) as tx:
        history = tx.diagnosis_events(result.case_id)
    record, *rechecks = [row["payload"]["accepted_assessments"][0] for row in history
                         if row["kind"] == "verification_report"]
    if independent_review:
        [review] = rechecks
        assert review["argument"]["reviewed_conflict_refs"] == [record["assessment_id"]]
        assert review["argument"]["observation_refs"] != record["argument"]["observation_refs"]
    else:
        assert not rechecks
    assert record["proposal"]["statement"] == prior_statement
    assert record["argument"]["subject_revision"] == record["argument"]["conflict_revision"]
    assert record["argument"]["coverage"] == "PREMISE_ONLY"
    (tmp_path / "conflict-proof.json").write_text(json.dumps({
        "authority": record, "explanation_graph": graph, "events": history,
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize("resource", ["MODEL_RAW_BYTES", "NETWORK_READ", "VERIFY_STEP"])
@pytest.mark.usefixtures("named_reasoning_refs")
async def test_budget_exhaustion_keeps_applicable_material_and_reporting(tmp_path, monkeypatch, resource):
    from anthill.contracts.enums import BudgetResource

    general = verifier = 0
    evidence = receipt = None
    limit = {"MODEL_RAW_BYTES": 184, "NETWORK_READ": 1, "VERIFY_STEP": 0}[resource]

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
                receipt = {"source": window["observation_id"], "quote": window["text"]}
                return tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
            assert payload["progress"]["remaining_budget"].get(resource, 0) == 0
            if resource == "MODEL_RAW_BYTES":
                assert not payload.get("evidence_working_set")
                assert not (payload.get("evidence_access_feedback") or {}).get("windows")
            elif resource == "NETWORK_READ":
                assert {"read_cli", "read_network"}.isdisjoint(payload["available_tools"])
            else:
                assert {"check_claims", "retry_obligation"}.isdisjoint(payload["available_tools"])
            return tools_reply("submit_verification_update", {"assessments": [{
                "ref": "local:a",
                "judgment": "SUPPORTED", "basis_refs": [receipt],
                "rationale": "The previously delivered configuration includes the deny rule.",
            }]}, ("report", {"assessment_refs": ["local:a"]}))
        general += 1
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Collect the configured policy.",
            })
        if general == 2:
            evidence = next(row["evidence_id"] for row in payload["context_pack"]["evidence_summary"]
                            if row.get("fact", {}).get("kind") == "raw_cli")
            return tools_reply(
                "verify_open",
                {
                    "goal": {"mode": "premise", "question": "Does sequence five have deny action?"},
                    "targets": [{"device": "CE"}],
                    "evidence_refs": [evidence],
                },
            )
        return tools_reply("abstain", {"reason": "End at the independently checked condition."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource(resource): limit},
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-12:]
    assert (general, verifier) == (3, 2), result.diagnosis_trace[-12:]
    [report] = events(result, "verification_report")
    assert report["agent_reported"] and report["agent_assessment"]["status"] == "SUPPORTED"
    assert len(report["reported_assessment_refs"]) == 1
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
            return tools_reply("submit_verification_update", {"assessments": [{
                "ref": "local:a",
                "judgment": "SUPPORTED", "basis_refs": evidence_refs,
                "rationale": "Each authorized device summary shows a peer in Established state.",
            }]}, ("report", {"assessment_refs": ["local:a"]}))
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
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Do both device summaries show an established peer?",
                    },
                    "targets": [
                        {"device": name, "vrf": "default", "afi_safi": "ipv4"}
                        for name in ("CE", "ISP")
                    ],
                    "evidence_refs": evidence_refs,
                    "object_refs": [row["subject_key"] for row in rows],
                },
            )
        return tools_reply("abstain", {"reason": "The comparison answers the assigned local question."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"),
        operations={"READ_BGP_PEER_STATUS"}, bgp_summary=peers,
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-12:]
    assert (general, verifier) == (4, 1), result.diagnosis_trace[-12:]
    [report] = events(result, "verification_report")
    [record] = report["accepted_assessments"]
    assert not report["cognition_refs"]
    assert set(record["argument"]["basis_refs"]) == set(evidence_refs)
    assert len(record["argument"]["observation_refs"]) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2
