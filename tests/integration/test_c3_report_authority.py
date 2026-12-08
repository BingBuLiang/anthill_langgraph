"""Independent verification through the native SDK, Host, and SQLite."""

import json

import httpx
import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import CONFIG, LOCALIZATION, SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import material_index

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_graph_export import export_graphs
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.network.environment import LabEnvironment


@pytest.mark.parametrize("scenario", [
    "supported", "refuted", "undetermined", "premise", "revised", "stale", "forged", "commit_failed",
    "claim_basis", "wrong_target", "forged_citation", "id_only", "scope_revised", "relation_only", "scoping_history", "unexplained",
    "delivery_retry", "delivery_interrupted",
])
async def test_native_report_controls_complete_rca(tmp_path, monkeypatch, scenario):
    refs = {}
    general = []
    verifier = []
    errors = []
    report_attempts = []
    independent_status = {
        "refuted": "REFUTED", "undetermined": "UNDETERMINED", "relation_only": None,
    }.get(scenario, "SUPPORTED")
    use_claim = scenario in {"claim_basis", "commit_failed", "scoping_history"}
    action = "permit" if scenario == "refuted" else "deny"
    needle = f"route-map FROM-ISP {action} 5"
    config = CONFIG.replace("route-map FROM-ISP deny 5", needle)
    rationale = (
        "The matching policy sequence permits the prefix, contradicting the inferred rejection."
        if scenario == "refuted"
        else "The inbound policy matches the destination prefix on the relevant peer and rejects it."
    )

    if scenario == "undetermined":
        rationale = "The local entry is visible, but its role in the reported path is unresolved."

    if scenario == "id_only":
        from anthill.diagnosis.general_diagnosis import supervisor

        compact = supervisor._compact_verification_feedback

        def omit_report_contents(feedback, *args):
            result = compact(feedback, *args)
            if isinstance(result, dict) and result.get("report_ref"):
                return {key: result[key] for key in ("goal_id", "report_ref")}
            return result

        monkeypatch.setattr(supervisor, "_compact_verification_feedback", omit_report_contents)

    if scenario == "commit_failed":
        append = DomainTransaction.append_diagnosis_event

        def fail_report_commit(self, case_id, sequence, event):
            if event["kind"] == "verification_report" and event["payload"].get("report_ref"):
                raise RuntimeError("injected REPORT transaction failure")
            return append(self, case_id, sequence, event)

        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_report_commit)

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        tools = {row["function"]["name"]: row["function"] for row in wire["tools"]}
        if messages[0]["content"].startswith("# Scoping Agent"):
            pack = payload["context_pack"]
            if not pack.get("observation_summary"):
                return tools_reply("read_cli", {
                    "device": "CE", "command": "show ip ospf neighbor json",
                    "purpose": "Observe the initial environment.",
                })
            return tools_reply("return_result", {
                "summary": "A local neighbor has been observed.",
                "unresolved": ["The actual communication path is not fully known."],
                "limitations": ["The peer has not been investigated."],
            })
        assert not {"submit_reasoning_update", "submit_verification_update"} & tools.keys()
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier.append(payload)
            assert "submit_verification_update" not in tools
            assert "assessment_refs" not in tools["report"]["parameters"]["properties"]
            if len(verifier) == 1:
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(refs["observation"], needle)["request"],
                })
            if len(verifier) == 2:
                window = next(row for row in payload["evidence_working_set"] if needle in row["text"])
                assert needle in window["text"]
                refs["hva_receipt"] = "receipt:" + window["receipt_id"]
                if scenario == "relation_only":
                    return tools_reply("submit_claims", {"relations": [{
                        "source_ref": refs["hva_receipt"], "target_ref": refs["hypothesis"],
                        "relation": "SUPPORTS", "reason": "The entry has the predicted policy action.",
                    }]})
                if use_claim:
                    return tools_reply("submit_claims", {"claims": [{
                        "ref": "local:policy", "statement": "The matching policy entry rejects the prefix.",
                        "status": "SUPPORTED", "rationale": rationale,
                        "basis_refs": [refs["hva_receipt"]],
                    }]})
                if scenario == "forged":
                    return tools_reply("report", {
                        "status": independent_status, "rationale": rationale,
                        "basis_refs": [refs["hva_receipt"]], "assignment_ref": "assignment:spoof",
                        "target_ref": "hyp:spoof",
                    })
            if scenario == "forged":
                assert len(verifier) == 3
                assert "TOOL_ARGUMENT_VALIDATION" in json.dumps(wire)
            if use_claim:
                assert len(verifier) in ({3, 4} if scenario == "scoping_history" else {3})
                [claim] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                           if row["kind"] == "claim"]
                refs["claim"] = claim["ref"]
                if scenario == "scoping_history" and len(verifier) == 3:
                    return tools_reply("relate", {"relations": [{
                        "source_ref": refs["hva_receipt"], "target_ref": claim["version_ref"],
                        "relation": "SUPPORTS", "reason": "The matching policy entry is a deny.",
                    }]})
            if scenario == "relation_only":
                assert len(verifier) == 3
                return tools_reply("report", {
                    "status": None, "rationale": "The policy action is present. I did not assess its causal role.",
                })
            return tools_reply("report", {
                "status": independent_status, "rationale": rationale,
                "basis_refs": [refs.get("claim", refs["hva_receipt"])],
            })

        if len(general) == 4 and scenario in {"delivery_retry", "delivery_interrupted"}:
            report_attempts.append(payload["feedback"])
            refs["report"] = payload["feedback"]["report_ref"]
            if len(report_attempts) == 1 or scenario == "delivery_interrupted":
                return httpx.Response(503, json={"error": "controlled REPORT delivery failure"})

        general.append(payload)
        turn = len(general)
        pack = payload["context_pack"]
        if turn == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read policy configuration.",
            })
        if turn == 2:
            raw = next(row for row in pack["evidence_catalog"] if row["content_kind"] == "RAW_CAPTURE")
            refs.update(observation=raw["observation_id"], anchor=raw["evidence_id"])
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(raw["observation_id"], "route-map FROM-ISP")["request"],
            })
        if turn == 3:
            window = next(row for row in payload["evidence_working_set"] if needle in row["text"])
            refs["gda_receipt"] = "receipt:" + window["receipt_id"]
            hypotheses = [{
                "mechanism": "The ingress policy rejects the target route before candidate selection.",
                "rationale": "An ingress policy could account for the missing route.",
                "fault_targets": ["CE"],
            }]
            if scenario in {"wrong_target", "scoping_history"}:
                hypotheses.append({
                    "mechanism": "A different mechanism explains the missing route.",
                    "rationale": "Keep a second candidate mechanism.",
                    "fault_targets": ["CE"],
                })
            return tools_reply("propose_hypotheses", {"hypotheses": hypotheses})
        if turn == 4:
            node, *others = pack["epistemic_state"]["hypotheses"]
            if scenario in {"wrong_target", "scoping_history"}:
                [other] = others
                assert other.get("evidence_assessment") is None
                if scenario == "wrong_target":
                    refs["wrong_target"] = other["ref"]
                else:
                    refs["competitor"] = other["ref"]
                    assert pack["scoping_result"]["unresolved"] == [
                        "The actual communication path is not fully known.",
                    ]
            refs["hypothesis"] = node["ref"]
            assert "observe" in tools
            goal = (
                {"mode": "premise", "question": "Check the policy action.",
                 "related_hypotheses": [node["ref"]]}
                if scenario == "premise"
                else {"mode": "full_mechanism", "hypothesis": node["ref"],
                      "investigation_focus": "Compare the hypothesis with the actual policy."}
            )
            return tools_reply("verify_open", {"goal": goal, "targets": [{"device": "CE"}]})
        if turn == 5:
            report = payload["feedback"]
            if scenario == "id_only":
                assert "observe" in tools and set(report) == {"goal_id", "report_ref"}
                refs["report"] = report["report_ref"]
                return tools_reply("revise_hypothesis", {
                    "ref": refs["hypothesis"], "rationale": "The report contents have yet to arrive.",
                })
            if scenario == "relation_only":
                assert report["status"] is None and report["basis_refs"] == []
                refs["report"] = report["report_ref"]
                return tools_reply("revise_hypothesis", {
                    "ref": refs["hypothesis"], "rationale": "The policy action merits further investigation.",
                })
            assert report["status"] == independent_status and report["rationale"] == rationale
            assert report["basis_refs"] == [refs.get("claim", refs["hva_receipt"])]
            assert report["execution_outcome"] == "COMPLETED"
            assert report["coverage"] == ("PREMISE_ONLY" if scenario == "premise" else "FULL_MECHANISM")
            refs["report"] = report["report_ref"]
            revise = {"ref": refs["hypothesis"], "status": independent_status, "rationale": rationale,
                      "basis_refs": [refs["gda_receipt"]]}
            if scenario == "revised":
                revise["mechanism"] = "A different ingress policy stage rejects the route."
            return tools_reply("revise_hypothesis", revise)
        if turn == 6 and scenario == "scope_revised":
            return tools_reply("revise_scope", {
                "proposed_targets": [{"device": "ISP"}],
                "rationale": "Inspect the upstream comparison device.",
            })
        if turn == (7 if scenario == "scope_revised" else 6):
            assert "observe" in tools
            if scenario == "scope_revised":
                readiness = payload["context_pack"]["conclusion_readiness"][refs["hypothesis"]]
                assert readiness["eligible_hva_report_refs"] == []
            if scenario == "stale":
                with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                    tx.mark_evidence_invalid("case:p01", refs["anchor"], "Configuration superseded")
            selected = refs.get("wrong_target", refs["hypothesis"])
            return tools_reply("conclude", {
                "selected_hypotheses": [selected],
                "report_refs": ["REPORT:nonexistent" if scenario == "forged_citation" else refs["report"]],
                "anchors": [{
                    "hypothesis_ref": selected, "kind": "CONFIGURATION", "device": "CE",
                    "localization": LOCALIZATION, "evidence_ref": refs["anchor"],
                    "span_ref": {"source": refs["observation"], "quote": needle},
                    "contribution": "Rejects the route before candidate selection.",
                }],
                "causal_adequacy": {"rationale": rationale, "evidence_refs": [refs["anchor"]]},
                "explained_symptoms": ["symptom-1"],
            })
        assert turn == (8 if scenario == "scope_revised" else 7)
        assert payload["admission_feedback"]["code"] in {
            "RCA_INDEPENDENT_HVA_REPORT_REQUIRED", "RCA_CONTESTED_MECHANISM",
            "REASONING_CONTEXT_CHANGED", "EVIDENCE_STALE", "RCA_UNEXPLAINED_SYMPTOMS",
        }
        if scenario == "unexplained":
            assert payload["admission_feedback"]["code"] == "RCA_UNEXPLAINED_SYMPTOMS"
            return tools_reply("abstain", {
                "reason": "The remaining symptom requires a separate explanation.",
                "unresolved": ["No observation establishes the cause of the second symptom."],
            })
        return tools_reply("abstain", {"reason": "Independent support for the selected mechanism is absent."})

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    options = {"scoping_limits": ScopingLimits(max_calls=3, case_reserve=())} if scenario == "scoping_history" else {}
    if scenario == "scope_revised":
        options["devices"] = ("CE", "ISP")
    if scenario == "unexplained":
        options["question"] = "The destination route on CE is missing. The BGP session on CE is down."
    result, store = await run_case(tmp_path, monkeypatch, provider, config=config, **options)
    (tmp_path / "c3-events.json").write_text(json.dumps(result.diagnosis_trace, indent=2))
    if errors:
        raise errors[0]
    if scenario == "commit_failed":
        assert not result.diagnosis_result
        assert not events(result, "verification_report_delivered")
        with store.transaction(write=False) as tx:
            journal = tx.diagnosis_events(result.case_id)
            assert not any(event["kind"] == "verification_report" for event in journal)
            cognition = [event["payload"] for event in journal
                         if event["kind"] == "cognition_committed"]
            assert cognition[-1]["claims"][0]["ref"] == refs["claim"]
            observation = tx.observation(result.case_id, refs["observation"])
        restarted = VerificationCaseApplication(
            environment=LabEnvironment(lab_name="offline", docker_endpoint="unused",
                                       docker_cli="/unavailable-device-transport"),
            domain_store=SQLiteDomainStore(store.path, read_only=True), allow_model_raw_output=True,
        )
        recovered = await restarted.recover_diagnosis(
            result.case_id, current_epochs=ContextEpochs(
                config_epoch=observation.payload["config_epoch"],
                state_epoch=observation.payload["state_epoch"],
            ),
        )
        epistemic = recovered["current_epistemic"]
        assert not epistemic["verification_reports"]
        assert refs["claim"] in {node["ref"] for node in epistemic["cognition_graph"]["nodes"]}
        return
    [report] = events(result, "verification_report")
    deliveries = events(result, "verification_report_delivered")
    assert len(deliveries) == int(scenario not in {"id_only", "delivery_interrupted"})
    assert report["report_ref"] == refs["report"]
    if deliveries:
        assert deliveries[0]["report_ref"] == report["report_ref"]
    assert report["assignment_ref"] == events(result, "verification_started")[0]["assignment_ref"]
    if scenario in {"delivery_retry", "delivery_interrupted"}:
        assert len(events(result, "verification_started")) == 1
        assert len(events(result, "verification_assignment")) == 1
        if scenario == "delivery_retry":
            assert len(report_attempts) == 2
            assert report_attempts[0] == report_attempts[1]
            assert ":retry:" in deliveries[0]["invocation"]
        else:
            assert len(report_attempts) > 1
            assert report_attempts == [report_attempts[0]] * len(report_attempts)
    assert report.get("conclusion") == independent_status and "accepted_assessments" not in report
    assert refs["hva_receipt"] != refs["gda_receipt"]
    if scenario == "relation_only":
        assert not report.get("basis_refs") and not report.get("material")
        [edge] = [edge for change in events(result, "cognition_committed")
                  for edge in change["relations"]]
        assert edge["relation"] == "SUPPORTS" and edge["target"]["ref"] == refs["hypothesis"]
    else:
        assert report["basis_refs"] == [refs.get("claim", refs["hva_receipt"])]
        assert report["material"][0]["ref"] == refs["hva_receipt"]
    if scenario == "claim_basis":
        assert report["claims"] == [{"ref": refs["claim"], "version": 1}]
        assert deliveries[0]["claim_versions"] == report["claims"]
    assert not events(result, "verification_read")
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        [durable] = [row for row in journal if row["kind"] == "verification_report"]
        assert durable["payload"] == report
        assert durable["epistemic_commit"]["assignment"]["assignment_ref"] == report["assignment_ref"]
        assert [row["payload"] for row in journal if row["kind"] == "verification_report_delivered"] == deliveries
        observation = tx.observation(result.case_id, refs["observation"])
        if scenario == "scope_revised":
            assert tx.scope(result.case_id).revision > report["scope_revision"]
            assert not tx.invalidations(result.case_id, refs["anchor"])
            assert any(row["kind"] == "scope_revised" for row in journal)
    if scenario == "delivery_interrupted":
        assert result.status is CaseStatus.FAILED and not result.diagnosis_result
        restarted = VerificationCaseApplication(
            environment=LabEnvironment(lab_name="offline", docker_endpoint="unused",
                                       docker_cli="/unavailable-device-transport"),
            domain_store=SQLiteDomainStore(store.path, read_only=True), allow_model_raw_output=True,
        )
        recovered = await restarted.recover_diagnosis(
            result.case_id, current_epochs=ContextEpochs(
                config_epoch=observation.payload["config_epoch"],
                state_epoch=observation.payload["state_epoch"],
            ),
        )
        [projection] = recovered["current_epistemic"]["verification_reports"]
        assert projection["report_ref"] == report["report_ref"]
        assert not projection["delivered"] and not projection["eligible_for_rca"]
        assert recovered["current_epistemic"]["metrics"]["llm_calls"] == 0
        return
    if scenario in {"supported", "forged", "claim_basis", "scoping_history", "delivery_retry"}:
        assert result.status == CaseStatus.COMPLETED, result.rendered_answer
        assert result.diagnosis_result.proposal.report_refs == (refs["report"],)
        assert result.diagnosis_result.anchor_bindings[refs["hypothesis"]].span is not None
    else:
        assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
        assert result.diagnosis_result is None
    assert export_graphs(store.path, result.case_id, tmp_path / "graphs") == {}
    graph_path = tmp_path / "graphs" / "cognition_graph.json"
    export = json.loads(graph_path.read_text())
    assert export["cognition_graph"] == result.context_pack.cognition_graph
    assert (tmp_path / "graphs" / "cognition_graph.svg").is_file()
    assert {node["kind"] for node in export["cognition_graph"]["nodes"]} <= {
        "claim", "hypothesis", "evidence",
    }
    if result.diagnosis_result:
        anchor = export["diagnosis_result"]["anchor_bindings"][refs["hypothesis"]]
        assert anchor["observation_id"] == refs["observation"]
        assert anchor["span"]["stream"] == "stdout"
    if scenario == "scoping_history":
        [handoff] = events(result, "scoping_result")
        assert handoff["outcome"] == "PARTIAL"
        assert any(row.ref == refs["competitor"] and row.evidence_assessment is None
                   for row in result.context_pack.epistemic_state.hypotheses)
        assert export["partial_diagnosis"] is None
        [hva_commit] = [row for row in events(result, "cognition_committed")
                        if row["producer"]["role"] == "diagnosis.verifier" and row["relations"]]
        [relation] = hva_commit["relations"]
        assert relation["relation"] == "SUPPORTS"
        assert relation["target"]["ref"] == refs["claim"]
        assert relation["source"]["ref"] == refs["hva_receipt"]
    if scenario == "unexplained":
        assert export["partial_diagnosis"]["unresolved"] == [
            "No observation establishes the cause of the second symptom.",
        ]
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(lab_name="offline", docker_endpoint="unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(store.path, read_only=True), allow_model_raw_output=True,
    )
    recovered = await restarted.recover_diagnosis(
        result.case_id, current_epochs=ContextEpochs(
            config_epoch=observation.payload["config_epoch"],
            state_epoch=observation.payload["state_epoch"],
        ),
    )
    [projection] = recovered["current_epistemic"]["verification_reports"]
    assert projection["report_ref"] == refs["report"]
    assert projection["delivered"] is (scenario != "id_only")
    assert projection["applicable"] is (scenario not in {"revised", "stale", "scope_revised"})
    assert projection["eligible_for_rca"] is (scenario in {
        "supported", "forged", "claim_basis", "scoping_history", "unexplained",
        "wrong_target", "forged_citation",
        "delivery_retry",
    })
    if scenario == "supported":
        revoked = VerificationCaseApplication(
            environment=LabEnvironment(lab_name="offline", docker_endpoint="unused",
                                       docker_cli="/unavailable-device-transport"),
            domain_store=SQLiteDomainStore(store.path, read_only=True),
            host_policy=HostPolicy(
                readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"},
                denied_operations={"READ_DEVICE_CONFIG"},
            ),
            allow_model_raw_output=True,
        )
        historical = await revoked.recover_diagnosis(
            result.case_id, current_epochs=ContextEpochs(
                config_epoch=observation.payload["config_epoch"],
                state_epoch=observation.payload["state_epoch"],
            ),
        )
        [withdrawn] = historical["current_epistemic"]["verification_reports"]
        assert withdrawn["report_ref"] == refs["report"] and withdrawn["delivered"]
        assert not withdrawn["applicable"] and not withdrawn["eligible_for_rca"]


async def test_distinct_hva_material_changes_decision_after_same_prefeedback_state(tmp_path, monkeypatch):
    read_config = {
        "device": "CE", "operation": "READ_DEVICE_CONFIG",
        "args": {"section": "bgp"}, "purpose": "Retrieve the ingress policy.",
    }

    async def branch(status):
        support = status == "SUPPORTED"
        action = "deny" if support else "permit"
        needle = f"route-map FROM-ISP {action} 5"
        rationale = (
            "The matching ingress sequence rejects the destination prefix."
            if support else "The matching ingress sequence permits the destination prefix."
        )
        gda, hva = [], []
        refs = {}
        errors = []

        def handle(request):
            wire = json.loads(request.content)
            if "tools" not in wire:
                return completion(content=SCOPING)
            messages = wire["messages"]
            payload = json.loads(messages[-1]["content"])
            if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
                hva.append(payload)
                if len(hva) == 1:
                    return tools_reply("read_network", read_config)
                if len(hva) == 2:
                    raw = next(row for row in payload["context"]["evidence_catalog"]
                               if row["content_kind"] == "RAW_CAPTURE")
                    refs.update(source=raw["observation_id"], raw=raw["evidence_id"])
                    return tools_reply("inspect_evidence", {
                        "request": inspect_stdout(refs["source"], needle)["request"],
                    })
                assert len(hva) == 3
                window = next(row for row in payload["evidence_working_set"] if needle in row["text"])
                refs["hva_basis"] = "receipt:" + window["receipt_id"]
                refs["hva_text"] = window["text"]
                return tools_reply("report", {"status": status, "rationale": rationale,
                                              "basis_refs": [refs["hva_basis"]]})
            gda.append(payload)
            if len(gda) == 1:
                return tools_reply("propose_hypotheses", {"hypotheses": [{
                    "mechanism": "The matching import policy rejects the route before selection.",
                    "rationale": "Evaluate the import decision as a candidate explanation.",
                    "fault_targets": ["CE"],
                }, {
                    "mechanism": "A downstream session problem prevents route propagation.",
                    "rationale": "Keep a competing mechanism open until evidence distinguishes them.",
                    "fault_targets": ["CE"],
                }]})
            if len(gda) == 2:
                hypothesis, competitor = payload["context_pack"]["epistemic_state"]["hypotheses"]
                assert competitor.get("evidence_assessment") is None
                refs.update(hypothesis=hypothesis["ref"], competitor=competitor["ref"])
                return tools_reply("verify_open", {
                    "goal": {"mode": "full_mechanism", "hypothesis": refs["hypothesis"]},
                    "targets": [{"device": "CE"}],
                })
            if len(gda) == 3:
                report = payload["feedback"]
                assert report["status"] == status
                assert report["rationale"] == rationale
                assert report["basis_refs"] == [refs["hva_basis"]]
                refs["report"] = report["report_ref"]
                return tools_reply("revise_hypothesis", {
                    "ref": refs["hypothesis"], "status": status, "rationale": rationale,
                    "report_refs": [refs["report"]],
                })
            if len(gda) == 4:
                [hypothesis_node] = [
                    node for node in payload["context_pack"]["cognition_graph"]["nodes"]
                    if node["ref"] == refs["hypothesis"]
                ]
                assert hypothesis_node["status"] == status and hypothesis_node["version"] == 1
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(refs["source"], needle)["request"],
                })
            if len(gda) == 5:
                bound = next(
                    row["version_ref"] for row in payload["context_pack"]["epistemic_state"]["hypotheses"]
                    if row["ref"] == refs["hypothesis"]
                )
                return tools_reply("conclude", {
                    "selected_hypotheses": [bound], "report_refs": [refs["report"]],
                    "anchors": [{
                        "hypothesis_ref": bound, "kind": "CONFIGURATION", "device": "CE",
                        "localization": LOCALIZATION, "evidence_ref": refs["raw"],
                        "span_ref": {"source": refs["source"], "quote": needle},
                        "contribution": "The ingress action applies to the destination route.",
                    }],
                    "causal_adequacy": {"rationale": rationale, "evidence_refs": [refs["raw"]]},
                    "explained_symptoms": ["symptom-1"],
                })
            assert len(gda) == 6 and not support
            assert payload["admission_feedback"]["code"] == "RCA_CONTESTED_MECHANISM"
            return tools_reply("abstain", {"reason": "The independent evidence refuted the proposed explanation."})

        def provider(request):
            try:
                return handle(request)
            except Exception as exc:
                errors.append(exc)
                raise

        path = tmp_path / status
        path.mkdir()
        with monkeypatch.context() as patch:
            result, store = await run_case(path, patch, provider, config=CONFIG.replace(
                "route-map FROM-ISP deny 5", needle,
            ))
        (path / "events.json").write_text(json.dumps(result.diagnosis_trace, indent=2))
        if errors:
            raise errors[0]
        with store.transaction(write=False) as tx:
            [report] = [event["payload"] for event in tx.diagnosis_events(result.case_id)
                        if event["kind"] == "verification_report"]
        assert report["conclusion"] == status
        assert report["basis_refs"] == [refs["hva_basis"]]
        assert len(events(result, "verification_read")) == 1
        pack = gda[1]["context_pack"]
        candidates = pack["epistemic_state"]["hypotheses"]
        assert len(candidates) == 2 and all(row.get("evidence_assessment") is None for row in candidates)
        assert not pack.get("observation_summary")
        assert not pack.get("evidence_summary")
        return (
            result.status, [
                {key: row[key] for key in ("mechanism", "rationale", "fault_targets")}
                for row in candidates
            ],
            refs["hva_text"], gda[2]["feedback"],
        )

    support, refute = await branch("SUPPORTED"), await branch("REFUTED")
    assert support[0] == CaseStatus.COMPLETED and refute[0] == CaseStatus.ABSTAINED
    assert support[1] == refute[1]
    assert "deny 5" in support[2] and "permit 5" in refute[2]
    assert support[3]["status"] != refute[3]["status"] and support[3]["rationale"] != refute[3]["rationale"]


async def test_accepted_open_goal_with_no_read_budget_is_blocked_without_handoff(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        assert not messages[0]["content"].startswith("# Hypothesis Verification Agent")
        payload = json.loads(messages[-1]["content"])
        general += 1
        if general == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The selected route is absent.",
                "rationale": "Check the local routing state.", "fault_targets": ["CE"],
            }]})
        if general == 2:
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "Check the selected route.",
                         "related_hypotheses": [hypothesis["ref"]]},
                "targets": [{"device": "CE", "prefix": "10.10.10.0/24",
                             "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"}],
            })
        assert general == 3
        assert payload["feedback"]["execution_outcome"] == "BLOCKED"
        return tools_reply("abstain", {"reason": "No authorized investigation path remains."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource.NETWORK_READ: 0},
    )
    assert result.status == CaseStatus.ABSTAINED and result.diagnosis_result is None
    [requested] = events(result, "verification_requested")
    assert not events(result, "verification_started")
    [report] = events(result, "verification_report")
    assert report["goal_id"] == requested["goal_id"]
    assert report["execution_outcome"] == "BLOCKED" and report["report_ref"] is None
    assert report["stop_reason"] == "NO_AUTHORIZED_VERIFICATION_PATH"
    assert not any(row.get("report_ref") for row in events(result, "verification_report_delivered"))
    with store.transaction(write=False) as tx:
        assert any(event["kind"] == "verification_report"
                   and event["payload"]["execution_outcome"] == "BLOCKED"
                   for event in tx.diagnosis_events(result.case_id))


async def test_two_selected_mechanisms_each_require_an_independent_report(tmp_path, monkeypatch):
    mechanisms = {
        "Ingress policy denies the target prefix.": "route-map FROM-ISP deny 5",
        "The peer applies FROM-ISP as its import policy.": "neighbor 192.0.2.6 route-map FROM-ISP in",
    }
    observations, reports, hypotheses = {}, {}, {}
    verifier_turns = {}
    errors = []

    def verify(ref):
        return tools_reply("verify_open", {
            "goal": {"mode": "full_mechanism", "hypothesis": ref}, "targets": [{"device": "CE"}],
        })

    def conclude(report_refs):
        return tools_reply("conclude", {
            "selected_hypotheses": list(hypotheses.values()), "report_refs": report_refs,
            "anchors": [{
                "hypothesis_ref": ref, "kind": "CONFIGURATION", "device": "CE",
                "localization": line, "evidence_ref": observations["raw"],
                "span_ref": {"source": observations["source"], "quote": line},
                "contribution": mechanism,
            } for mechanism, ref in hypotheses.items() for line in [mechanisms[mechanism]]],
            "causal_adequacy": {
                "rationale": "The configured peer binding and matching policy jointly explain the symptom.",
                "evidence_refs": [observations["raw"]],
            },
            "explained_symptoms": ["symptom-1"],
        })

    general = 0

    def handle(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            goal = payload["goal"]
            assignment = goal["proposition"]
            line = mechanisms[assignment]
            turns = verifier_turns[assignment] = verifier_turns.get(assignment, 0) + 1
            if turns == 1:
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(observations["source"], line)["request"],
                })
            window = next(row for row in payload["evidence_working_set"] if line in row["text"])
            return tools_reply("report", {
                "status": "SUPPORTED", "rationale": f"The assigned mechanism is supported by `{line}`.",
                "basis_refs": ["receipt:" + window["receipt_id"]],
            })

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                "purpose": "Observe the relevant configuration.",
            })
        if general == 2:
            raw = next(row for row in pack["evidence_catalog"] if row["content_kind"] == "RAW_CAPTURE")
            observations.update(source=raw["observation_id"], raw=raw["evidence_id"])
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(raw["observation_id"], "FROM-ISP")["request"],
            })
        if general == 3:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": mechanism, "rationale": "Investigate whether the configuration explains the symptom.",
                "fault_targets": ["CE"],
            } for mechanism in mechanisms]})
        if general == 4:
            hypotheses.update({row["mechanism"]: row["ref"] for row in pack["epistemic_state"]["hypotheses"]})
            return verify(next(iter(hypotheses.values())))
        if general in {5, 7}:
            verdict = payload["feedback"]
            assert verdict["status"] == "SUPPORTED" and verdict["coverage"] == "FULL_MECHANISM"
            reports[verdict["target_ref"]] = verdict["report_ref"]
            return conclude(list(reports.values()))
        assert general == 6
        assert payload["admission_feedback"]["code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
        return verify(next(ref for ref in hypotheses.values() if ref not in reports))

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.COMPLETED, result.diagnosis_trace[-6:]
    assert len(result.diagnosis_result.anchor_bindings) == 2
    assert set(result.diagnosis_result.proposal.report_refs) == set(reports.values())
    assert not events(result, "verification_read")
    with store.transaction(write=False) as tx:
        persisted = [event["payload"] for event in tx.diagnosis_events(result.case_id)
                     if event["kind"] == "verification_report"]
    assert len(persisted) == 2
    assert {row["target_ref"]: row["report_ref"] for row in persisted} == reports
    assert len({row["assignment_ref"] for row in persisted}) == 2


@pytest.mark.parametrize(("local_only", "withhold_refutation"), [(False, False), (True, False), (False, True)])
async def test_only_full_refutation_requires_an_independent_review(
    tmp_path, monkeypatch, local_only, withhold_refutation,
):
    from test_runtime_p01 import READ_ROUTE

    if withhold_refutation:
        from anthill.diagnosis.general_diagnosis import supervisor

        compact = supervisor._compact_verification_feedback

        def index_counterevidence(feedback):
            result = compact(feedback)
            if isinstance(result, dict) and result.get("status") == "REFUTED":
                return {key: result[key] for key in ("goal_id", "report_ref")}
            return result

        monkeypatch.setattr(supervisor, "_compact_verification_feedback", index_counterevidence)

    turns = 0
    verifier = {}
    refs = {}
    errors = []
    checks = (
        ("deny 5", "SUPPORTED", "The matching policy snapshot shows a deny."),
        ("permit 5", "REFUTED", "An independent capture shows the matching sequence permitting the prefix."),
        ("deny 5", "SUPPORTED", "The deny and permit captures disagree. The scoped normalized configuration capture supports the deny reading."),
    )

    def verify():
        goal = {"mode": "full_mechanism", "hypothesis": refs["hyp"]}
        if local_only and "support" in refs:
            goal = {"mode": "premise", "question": "Does this captured local policy entry deny the prefix?",
                    "related_hypotheses": [refs["hyp"]]}
        return tools_reply("verify_open", {
            "goal": goal,
            "targets": [{"device": "CE"}],
        })

    def conclude(report):
        return tools_reply("conclude", {
            "selected_hypotheses": [refs["hyp"]], "report_refs": [report],
            "anchors": [{
                "hypothesis_ref": refs["hyp"], "kind": "NON_CONFIGURATION",
                "device": "CE", "localization": "CE local routing state",
                "evidence_ref": refs["anchor"], "contribution": "The reachability symptom is observed here.",
            }],
            "causal_adequacy": {
                "rationale": "The route observation and independent policy evaluation support the adopted mechanism.",
                "evidence_refs": [refs["anchor"]],
            }, "explained_symptoms": ["symptom-1"],
        })

    def change_policy(old, new):
        fixture = tmp_path / "fake_docker_p4a1.py"
        original = fixture.read_text()
        assert f"route-map FROM-ISP {old}" in original
        fixture.write_text(original.replace(f"route-map FROM-ISP {old}", f"route-map FROM-ISP {new}"))

    def handle(request):
        nonlocal turns
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            check = len([key for key in ("support", "refute") if key in refs])
            needle, status, rationale = checks[check]
            verifier[check] = verifier.get(check, 0) + 1
            step = verifier[check]
            if check == 2 and step in {1, 2}:
                line = "permit 5" if step == 1 else "deny 5"
                if step == 2:
                    window = next(row for row in payload["evidence_working_set"] if "permit 5" in row["text"])
                    refs["review_counter_receipt"] = "receipt:" + window["receipt_id"]
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(refs["sources"][line], line)["request"],
                })
            if step == 1:
                if check == 1:
                    return tools_reply("read_cli", {"request": {
                        "device": "CE", "command": "show running-config bgpd",
                        "purpose": "Obtain a separate authorized capture of the policy.",
                    }})
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Retrieve the independent policy capture.",
                })
            if step == 2:
                raw = next(row for row in payload["context"]["evidence_catalog"]
                           if row["content_kind"] == "RAW_CAPTURE"
                           and row["observation_id"] not in refs["used_observations"])
                refs["used_observations"].add(raw["observation_id"])
                refs["sources"][needle] = raw["observation_id"]
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(raw["observation_id"], needle)["request"],
                })
            assert step == 3
            window = next(row for row in payload["evidence_working_set"] if needle in row["text"])
            arguments = {"status": status, "rationale": rationale,
                         "basis_refs": ["receipt:" + window["receipt_id"]]}
            if check == 2:
                [counter] = payload["context"]["prior_verification_reports"]
                assert counter["report_ref"] == refs["refute"] and counter["status"] == "REFUTED"
                arguments["reviewed_report_refs"] = [counter["report_ref"]]
                arguments["basis_refs"].append(refs["review_counter_receipt"])
            return tools_reply("report", arguments)

        turns += 1
        pack = payload["context_pack"]
        if turns == 1:
            return tools_reply("read_network", READ_ROUTE)
        if turns == 2:
            [route] = material_index(pack)
            refs.update(anchor=route["evidence_id"], used_observations={route["observation_id"]}, sources={})
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(route["observation_id"], "10.10.10.0/24")["request"],
            })
        if turns == 3:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The inbound policy action accounts for the route symptom.",
                "rationale": "Check the attached ingress policy.", "fault_targets": ["CE"],
            }]})
        if turns == 4:
            [hypothesis] = pack["epistemic_state"]["hypotheses"]
            refs["hyp"] = hypothesis["ref"]
            return verify()
        if turns == 5:
            assert payload["feedback"]["status"] == "SUPPORTED"
            refs["support"] = payload["feedback"]["report_ref"]
            change_policy("deny 5", "permit 5")
            return verify()
        if turns == 6:
            if withhold_refutation:
                assert set(payload["feedback"]) == {"goal_id", "report_ref"}
            else:
                assert payload["feedback"]["status"] == "REFUTED"
            refs["refute"] = payload["feedback"]["report_ref"]
            return conclude(refs["support"])
        if turns == 7:
            assert payload["admission_feedback"]["code"] == "RCA_CONTESTED_MECHANISM"
            return verify()
        if turns == 8:
            verdict = payload["feedback"]
            assert verdict["reviewed_report_refs"] == [refs["refute"]]
            refs["reviewed_support"] = verdict["report_ref"]
            if withhold_refutation:
                assert pack["conclusion_readiness"][refs["hyp"]]["e_gate"] == "CONTESTED"
            return conclude(refs["reviewed_support"])
        assert withhold_refutation
        if turns == 9:
            assert payload["admission_feedback"]["code"] == "RCA_CONTESTED_MECHANISM"
            return tools_reply("look", {"request": {"operation": "get_cognition_graph", "refs": [refs["refute"]]}})
        assert turns == 10
        [counter] = pack["evidence_access_feedback"]["verification_reports"]
        assert counter["status"] == "REFUTED" and counter["rationale"] == checks[1][2]
        return conclude(refs["reviewed_support"])

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        quotas={BudgetResource.LLM_CALL: 28, BudgetResource.NETWORK_READ: 10},
    )
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.COMPLETED, result.rendered_answer
    with store.transaction(write=False) as tx:
        reports = [event["payload"] for event in tx.diagnosis_events(result.case_id)
                   if event["kind"] == "verification_report"]
    if withhold_refutation:
        deliveries = {event["report_ref"]: event["invocation"]
                      for event in events(result, "verification_report_delivered")}
        assert deliveries[refs["refute"]] == "diagnosis:9"
    if local_only:
        assert [report["conclusion"] for report in reports] == ["SUPPORTED", "REFUTED"]
        assert reports[-1]["coverage"] == "PREMISE_ONLY"
        assert result.diagnosis_result.proposal.report_refs == (reports[0]["report_ref"],)
    else:
        assert [report["conclusion"] for report in reports] == ["SUPPORTED", "REFUTED", "SUPPORTED"]
        assert len({report["basis_refs"][0] for report in reports}) == 3
        assert reports[-1]["reviewed_report_refs"] == [reports[1]["report_ref"]]
        assert result.diagnosis_result.proposal.report_refs == (reports[-1]["report_ref"],)


@pytest.mark.parametrize(("retired_gda", "retired_hva"), [
    ("submit_reasoning_update", "submit_verification_update"),
    ("verify_formal", "check_claims"),
    ("external_analysis", "batfish_analysis"),
])
async def test_retired_tools_are_unavailable_even_when_named_in_a_native_reply(
    tmp_path, monkeypatch, retired_gda, retired_hva,
):
    menus = {}
    general = 0
    verifier = 0

    def provider(request):
        nonlocal general, verifier
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        menu = {item["function"]["name"] for item in wire["tools"]}
        retired = {"submit_reasoning_update", "submit_verification_update", "resolve_unknown",
                   "record_assessment", "apply_config", "verify_formal", "check_claims", "retry_obligation"}
        assert not retired & menu
        assert not {name for name in menu if "batfish" in name or "external_analysis" in name}
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            menus["hva"] = menu
            assert {"claim", "relate", "report"} <= menu
            if verifier == 1:
                return tools_reply(retired_hva, {})
            assert "TOOL_NOT_EXPOSED" in json.dumps(wire)
            return tools_reply("report", {"status": None, "rationale": "No evidence was gathered."})
        general += 1
        menus["gda"] = menu
        if general == 1:
            assert {"hypothesize", "claim", "relate"} <= menu
            return tools_reply(retired_gda, {"hypotheses": [{
                "mechanism": "Retired tool must not write this candidate.",
                "rationale": "This argument belongs to an exited interface.",
                "fault_targets": ["CE"],
            }]})
        if general == 2:
            assert "TOOL_NOT_EXPOSED" in json.dumps(wire)
            assert not payload["context_pack"].get("epistemic_state", {}).get("hypotheses")
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The configured route may be absent.",
                "rationale": "Check the route state.", "fault_targets": ["CE"],
            }]})
        if general == 3:
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "Is the destination route installed?",
                         "related_hypotheses": payload["committed_hypothesis_refs"]},
                "targets": [{"device": "CE"}],
            })
        assert payload["feedback"]["status"] is None
        return tools_reply("abstain", {"reason": "Independence was not established."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status == CaseStatus.ABSTAINED and verifier == 2, json.dumps(result.diagnosis_trace[-12:])
    assert set(menus) == {"gda", "hva"}
    with store.transaction(write=False) as tx:
        assert sum(row["kind"] == "cognition_committed" for row in tx.diagnosis_events(result.case_id)) == 1
        assert not tx.observations(result.case_id)


def test_legacy_repair_cli_is_rejected_before_opening_a_database(tmp_path):
    from anthill.entrypoints.cli import build_parser

    path = tmp_path / "unused.sqlite3"
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(["repair", "--state-db", str(path)])
    assert error.value.code == 2
    assert not path.exists()
