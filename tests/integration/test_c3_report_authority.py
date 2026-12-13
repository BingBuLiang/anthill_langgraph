"""Independent verification through the native SDK, Host, and SQLite."""

from argparse import Namespace
import json

import httpx
from native_tool_fixture import stored_material
import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import CONFIG, LOCALIZATION, SCOPING, completion, events, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.case.application import VerificationCaseApplication
from anthill.infrastructure.diagnosis_graph_export import export_graphs
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.host.policy import HostPolicy
from anthill.communication.delivery import committed_report, report_delivery_record_matches
from anthill.communication.messages import AgentEndpoint, CommunicationAction, communication_message_id
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import OutputSpec
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.network.environment import LabEnvironment


@pytest.mark.parametrize("scenario", [
    "supported", "refuted", "undetermined", "premise", "revised", "stale", "forged", "commit_failed",
    "claim_basis", "wrong_target", "forged_citation", "id_only", "scope_revised", "relation_only", "scoping_history", "unexplained",
    "delivery_retry", "delivery_interrupted", "aggregated", "partial_report", "ctbench_research_e2e",
])
async def test_native_report_controls_complete_rca(tmp_path, monkeypatch, scenario):
    refs = {}
    general = []
    verifier = []
    errors = []
    report_attempts = []
    independent_status = {
        "refuted": "REFUTED", "undetermined": "UNDETERMINED", "partial_report": "PROVISIONAL", "relation_only": None,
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
                return {key: result[key] for key in ("request_ref", "report_ref")}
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
            if not pack.get("materials"):
                return tools_reply("read_cli", {
                    "device": "CE", "command": "show ip ospf neighbor json",
                    "purpose": "Observe the initial environment.",
                })
            return tools_reply("handoff", {
                "handoff_readiness": "PARTIAL",
                "unresolved_premises": [{
                    "premise": "The actual communication path is not fully known.",
                    "impact_on_diagnosis": "The peer has not been investigated.",
                }],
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
                window = next(row for row in material_ranges(payload) if needle in row["text"])
                assert needle in window["text"]
                refs["hva_receipt"] = window["source_ref"]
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
            raw = next(row for row in pack["materials"] if "evidence_id" in row)
            refs.update(observation=raw["ref"], anchor=raw["evidence_id"])
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(raw["ref"], "route-map FROM-ISP")["request"],
            })
        if turn == 3:
            window = next(row for row in material_ranges(payload) if needle in row["text"])
            refs["gda_receipt"] = window["source_ref"]
            refs["gda_span"] = window["evidence_ref"]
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
                    [premise] = pack["initial_handoff"]["payload"]["unresolved_premises"]
                    assert premise["premise"] == "The actual communication path is not fully known."
            refs["hypothesis"] = node["ref"]
            assert "observe" in tools
            goal = (
                {"mode": "premise", "question": "Check the policy action.",
                 "related_hypotheses": [node["ref"]]}
                if scenario in {"premise", "partial_report"}
                else {"mode": "full_mechanism", "hypothesis": node["ref"],
                      "investigation_focus": "Compare the hypothesis with the actual policy."}
            )
            return tools_reply("verify_open", {"goal": goal, "targets": [{"device": "CE"}]})
        if turn == 5:
            report = payload["feedback"]
            if scenario == "id_only":
                assert "observe" in tools and set(report) == {"request_ref", "report_ref"}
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
            assert report["coverage"] == ("PREMISE_ONLY" if scenario in {"premise", "partial_report"} else "FULL_MECHANISM")
            refs["report"] = report["report_ref"]
            revise = {"ref": refs["hypothesis"], "status": independent_status, "rationale": rationale,
                      "basis_refs": [refs["gda_receipt"]]}
            if scenario in {"supported", "ctbench_research_e2e"}:
                revise["report_refs"] = [refs["report"]]
            if scenario == "revised":
                revise["mechanism"] = "A different ingress policy stage rejects the route."
            return tools_reply("revise_hypothesis", revise)
        if turn == 6 and scenario == "scope_revised":
            return tools_reply("revise_scope", {
                "proposed_targets": [{"device": "ISP"}],
                "rationale": "Inspect the upstream comparison device.",
            })
        if turn == 6 and scenario == "partial_report":
            return tools_reply("respond", {
                "decision": "partial", "summary": "The BGP configuration contains a matching deny sequence.",
                "basis": [refs["gda_span"]], "reports": [refs["report"]],
                "unresolved": ["The selected prefix on the relevant peer was not independently established."],
            })
        if turn == 6 and scenario == "aggregated":
            assert pack["output_spec"]["fault_reasons_by_locator"] == {"destination-IP": ["import-policy"]}
            return tools_reply("respond", {
                "decision": "complete", "summary": "The policy rejects the target prefix.",
                "selected": [{
                    "hypothesis": "claim:wrong", "reports": [refs["report"]],
                    "anchor": {
                        "device": "OTHER", "object": "FROM-ISP", "entry": needle,
                        "fault_kind": "INCORRECT",
                        "evidence": refs["gda_span"], "fault_reason": "unlisted",
                    },
                }],
                "basis": [refs["gda_span"], "cap:locator-only"],
                "explained_symptoms": [{"symptom": "unknown", "explanation": "Filtering."}],
            })
        if turn == (7 if scenario in {"scope_revised", "aggregated"} else 6):
            if scenario == "aggregated":
                feedback = payload["admission_feedback"]
                assert feedback["available_responses"] == ["complete", "partial", "abstain"]
                assert {row["field"] for row in feedback["errors"]} == {
                    "selected[0].hypothesis", "selected[0].anchor.device",
                    "selected[0].anchor.fault_reason", "basis[1]",
                    "explained_symptoms[0].symptom",
                }
                assert {row["field"] for row in feedback["unchecked"]} == {
                    "selected[0].reports", "selected[0].anchor.device", "explained_symptoms",
                }
                assert payload["admission_correction"]["consecutive_rejections"] == 1
            assert "observe" in tools
            if scenario == "scope_revised":
                readiness = payload["context_pack"]["conclusion_readiness"][refs["hypothesis"]]
                assert readiness["eligible_hva_report_refs"] == []
            if scenario == "stale":
                db = SQLiteDomainStore(tmp_path / "p01.db")
                with db.transaction() as tx:
                    tx.mark_evidence_invalid("case:p01", stored_material(db, "case:p01")[refs["anchor"]], "Configuration superseded")
            selected = refs.get("wrong_target", refs["hypothesis"])
            if scenario == "unexplained":
                return tools_reply("respond", {
                    "decision": "complete", "summary": rationale, "basis": [refs["gda_span"]],
                    "selected": [{"hypothesis": selected, "reports": [refs["report"]], "anchor": {
                        "device": "CE", "object": "FROM-ISP", "entry": needle,
                        "fault_kind": "INCORRECT",
                        "evidence": refs["gda_span"],
                    }}],
                    "explained_symptoms": [{"symptom": pack["diagnosis_goal"]["symptoms"][0]["symptom_id"],
                                            "explanation": rationale, "hypotheses": [selected]}],
                })
            return tools_reply("conclude", {
                "selected_hypotheses": [selected],
                "report_refs": ["REPORT:nonexistent" if scenario == "forged_citation" else refs["report"]],
                "anchors": [{
                    "hypothesis_ref": selected, "kind": "CONFIGURATION", "device": "CE",
                    "localization": LOCALIZATION, "evidence_ref": refs["anchor"],
                    "span_ref": refs["gda_span"], "entry": needle, "object": "FROM-ISP",
                    "contribution": "Rejects the route before candidate selection.",
                    **({"fault_reason": "import-policy", "destination": "10.10.10.1"}
                       if scenario == "aggregated" else {}),
                }],
                "causal_adequacy": {
                    "rationale": rationale,
                    "evidence_refs": [refs["gda_span"], *(
                        [refs["claim"] + "@1"] if scenario == "claim_basis" else []
                    )],
                },
                "explained_symptoms": ["symptom-1"],
            })
        assert turn == (8 if scenario == "scope_revised" else 7)
        expected_failure = {
            "undetermined": "RCA_REPORT_NOT_SUPPORTED",
            "premise": "RCA_REPORT_PREMISE_ONLY",
            "revised": "RCA_REPORT_MECHANISM_CHANGED",
            "wrong_target": "RCA_REPORT_TARGET_MISMATCH",
            "forged_citation": "RCA_REPORT_NOT_DELIVERED",
            "id_only": "RCA_REPORT_NOT_DELIVERED",
            "scope_revised": "RCA_REPORT_SCOPE_CHANGED",
            "relation_only": "RCA_REPORT_NOT_INDEPENDENT",
        }
        if scenario in expected_failure:
            assert payload["admission_feedback"]["code"] == expected_failure[scenario]
        else:
            assert payload["admission_feedback"]["code"] in {
                "RCA_CONTESTED_MECHANISM", "REASONING_CONTEXT_CHANGED", "EVIDENCE_STALE",
                "EVIDENCE_SPAN_STALE", "RCA_SYMPTOM_ID_REQUIRED", "RCA_UNEXPLAINED_SYMPTOMS",
            }
        if scenario == "unexplained":
            assert any(row["code"] == "RCA_UNEXPLAINED_SYMPTOMS"
                       for row in payload["admission_feedback"]["errors"])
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
    if scenario == "ctbench_research_e2e":
        from anthill.case.application import DEFAULT_QUOTAS
        from anthill.host.budget import ACCESS_LIMITS
        from anthill.host.structured import CASE_MODEL_CALL_LIMIT
        from scripts.run_ctbench import _configure_scoping, _initial_scoping_limits

        args = Namespace(scoping_only=False, probe=None)
        _configure_scoping(args, {"scoping_research": "True", "scoping_research_max_requests": "24"})
        assert not args.scoping_only
        options["scoping_limits"] = _initial_scoping_limits(args)
        options["quotas"] = {**ACCESS_LIMITS, **DEFAULT_QUOTAS, BudgetResource.LLM_CALL: CASE_MODEL_CALL_LIMIT}
    if scenario == "scope_revised":
        options["devices"] = ("CE", "ISP")
    if scenario == "unexplained":
        options["question"] = "The destination route on CE is missing. The BGP session on CE is down."
    if scenario == "aggregated":
        options["output_spec"] = OutputSpec(
            format="LINE_RECORDS", fields=("fault-node", "destination-IP", "fault-reason"),
            delimiter=";", fault_reasons_by_locator={"destination-IP": ("import-policy",)},
        )
    result, store = await run_case(tmp_path, monkeypatch, provider, config=config, **options)
    (tmp_path / "c3-events.json").write_text(json.dumps(result.diagnosis_trace, indent=2))
    if scenario == "ctbench_research_e2e":
        [handoff] = events(result, "scoping_result")
        assert handoff["handoff_mode"] == "AUTONOMOUS_RETURN"
        assert events(result, "scoping_handoff_delivered")
        assert general and verifier
        assert events(result, "verification_report_delivered")
        with store.transaction(write=False) as tx:
            _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.limits[BudgetResource.LLM_CALL] == 36
        assert budget.limits[BudgetResource.NETWORK_READ] is None
        assert budget.limits[BudgetResource.EVIDENCE_ACCESS] is None
    if errors:
        raise errors[0]
    if scenario == "commit_failed":
        assert not result.diagnosis_result
        assert not events(result, "verification_report_delivered")
        with store.transaction(write=False) as tx:
            journal = tx.diagnosis_events(result.case_id)
            assert not any(event["kind"] == "verification_report" for event in journal)
            [attempt] = [event["payload"] for event in journal
                         if event["kind"] == "verification_action_result"
                         and event["payload"].get("outcome") == "STOPPED"
                         and event["payload"].get("action_kind") == "REPORT_VERIFICATION"]
            sender = AgentEndpoint(role="diagnosis.verifier")
            formal_id = communication_message_id("REPORT", result.case_id, sender, CommunicationAction(
                invocation=attempt["native_invocation"], call_id=attempt["native_call_id"],
            ))
            assert tx.communication_sent(result.case_id, formal_id, sender=sender) is None
            cognition = [event["payload"] for event in journal
                         if event["kind"] == "cognition_committed"]
            assert cognition[-1]["claims"][0]["ref"] == refs["claim"]
            observation = tx.observation(result.case_id, stored_material(store, result.case_id)[refs["observation"]])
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
    [audit] = events(result, "diagnosis_stopped")[0]["verification_reports"]
    assert audit["producer"] == {
        "role": "diagnosis.verifier", "assignment_ref": report["assignment_ref"],
    }
    assert audit["delivered"] == bool(deliveries)
    assert audit["adopted_in_revise"] is (scenario in {"supported", "ctbench_research_e2e"})
    assert audit["adopted_in_response"] == bool(
        result.diagnosis_result and report["report_ref"] in result.diagnosis_result.proposal.report_refs
    )
    assert result.context_pack.prior_verification_reports == ([audit] if deliveries else [])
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
    index = stored_material(store, result.case_id)
    refs = {k: index.get(v, v) if isinstance(v, str) else v for k, v in refs.items()}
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
        all_bindings = result.diagnosis_result.basis_bindings
        binding = next(row for row in all_bindings
                       if row.reference == refs["claim"] + "@1")
        assert binding.claims[0].version == 1 and binding.sources[0].span is not None
        direct = next(row for row in all_bindings if row.reference == refs["gda_span"])
        adopted = next(row for row in all_bindings if row.reference == report["report_ref"])
        hava_id = refs["hva_receipt"].removeprefix("receipt:")
        gda_id = refs["gda_receipt"].removeprefix("receipt:")
        assert adopted.claims == binding.claims
        # GDA has the full config while HVA cites an exact entry. Sharing an
        # observation does not create an exact-span reverse link.
        assert not direct.claims and direct.sources[0].span != binding.sources[0].span
        assert binding.sources[0].claims == adopted.sources[0].claims == binding.claims
        assert direct.sources[0].citation_receipt_ids == (gda_id,)
        assert binding.sources[0].citation_receipt_ids == adopted.sources[0].citation_receipt_ids == (hava_id,)
        assert report["material_receipts"] == {refs["hva_receipt"]: [hava_id]}
        assert report["claim_sources"] == {refs["claim"]: [refs["hva_receipt"]]}
        assert report["claims"] == [{"ref": refs["claim"], "version": 1}]
        assert deliveries[0]["claim_versions"] == report["claims"]
    assert not events(result, "verification_read")
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        [durable] = [row for row in journal if row["kind"] == "verification_report"]
        assert "rationale" not in durable["payload"] and "basis_refs" not in durable["payload"]
        assert committed_report(tx, result.case_id, durable["payload"]).model_dump(
            mode="json", exclude_defaults=True,
        ) == report
        assert durable["epistemic_commit"]["assignment"]["assignment_ref"] == report["assignment_ref"]
        recorded_delivery = [row["payload"] for row in journal if row["kind"] == "verification_report_delivered"]
        assert len(recorded_delivery) == len(deliveries)
        assert all(report_delivery_record_matches(committed_report(tx, result.case_id, durable["payload"]), row)
                   for row in recorded_delivery)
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
        assert projection == audit
        assert not projection["delivered"] and not projection["eligible_for_rca"]
        assert recovered["current_epistemic"]["metrics"]["llm_calls"] == 0
        return
    if scenario == "partial_report":
        assert result.status == CaseStatus.COMPLETED and result.diagnostic_decision == "partial"
        assert result.diagnosis_result.proposal.report_refs == (refs["report"],)
        assert not result.diagnosis_result.proposal.anchors
    elif scenario in {
        "supported", "forged", "claim_basis", "scoping_history", "delivery_retry", "aggregated", "ctbench_research_e2e",
    }:
        assert result.status == CaseStatus.COMPLETED, result.rendered_answer
        assert result.diagnosis_result.proposal.report_refs == (refs["report"],)
        assert result.diagnosis_result.anchor_bindings[refs["hypothesis"]].span is not None
    else:
        assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
        assert result.diagnosis_result.diagnostic_decision == "abstain"
    assert export_graphs(store.path, result.case_id, tmp_path / "graphs") == {}
    graph_path = tmp_path / "graphs" / "cognition_graph.json"
    export = json.loads(graph_path.read_text())
    assert export["cognition_graph"] == result.context_pack.cognition_graph
    assert (tmp_path / "graphs" / "cognition_graph.svg").is_file()
    assert {node["kind"] for node in export["cognition_graph"]["nodes"]} <= {
        "claim", "hypothesis", "evidence",
    }
    if result.diagnosis_result.diagnostic_decision == "complete":
        anchor = export["diagnosis_result"]["anchor_bindings"][refs["hypothesis"]]
        assert anchor["observation_id"] == refs["observation"]
        assert anchor["span"]["stream"] == "stdout"
        owned = {row["receipt_id"] for row in events(result, "evidence_window_delivered")
                 if row["actor"].startswith("diagnosis.general")
                 and row.get("evidence_ref") == anchor["span"]["span_id"]}
        assert anchor["citation_receipt_ids"] and set(anchor["citation_receipt_ids"]) <= owned
        assert refs["hva_receipt"].removeprefix("receipt:") not in anchor["citation_receipt_ids"]
    if scenario == "scoping_history":
        [handoff] = events(result, "scoping_result")
        assert handoff["outcome"] == "PARTIAL"
        assert any(row.ref == refs["competitor"] and row.evidence_assessment is None
                   for row in result.context_pack.epistemic_state.hypotheses)
        assert export["investigation_snapshot"] is None
        [hva_commit] = [row for row in events(result, "cognition_committed")
                        if row["producer"]["role"] == "diagnosis.verifier" and row["relations"]]
        [relation] = hva_commit["relations"]
        assert relation["relation"] == "SUPPORTS"
        assert relation["target"]["ref"] == refs["claim"]
        assert relation["source"]["ref"] == refs["hva_receipt"]
    if scenario == "unexplained":
        assert export["diagnosis_result"]["proposal"]["limitations"] == [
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
    assert projection == audit
    assert projection["report_ref"] == refs["report"]
    assert projection["delivered"] is (scenario != "id_only")
    assert projection["applicable"] is (scenario not in {"revised", "stale", "scope_revised"})
    assert projection["eligible_for_rca"] is (scenario in {
        "supported", "forged", "claim_basis", "scoping_history", "unexplained",
        "wrong_target", "forged_citation",
        "delivery_retry", "aggregated", "ctbench_research_e2e",
    })
    if scenario == "aggregated":
        assert result.rendered_answer == "CE;10.10.10.1;import-policy"
        assert len(events(result, "verification_assignment")) == 1
        assert len(events(result, "diagnosis_turn_rejected")) == 1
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
        open_question = status == "UNDETERMINED"
        needle = {
            "SUPPORTED": "route-map FROM-ISP deny 5",
            "REFUTED": "route-map FROM-ISP permit 5",
            "UNDETERMINED": "route-map FROM-ISP permit 90",
        }[status]
        rationale = {
            "SUPPORTED": "The matching ingress sequence rejects the destination prefix.",
            "REFUTED": "The matching ingress sequence permits the destination prefix.",
            "UNDETERMINED": "A policy exists, but the investigated configuration does not establish peer attachment.",
        }[status]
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
                    raw = next(row for row in payload["context"]["materials"]
                               if "evidence_id" in row)
                    refs.update(source=raw["ref"], raw=raw["evidence_id"])
                    return tools_reply("inspect_evidence", {
                        "request": inspect_stdout(refs["source"], needle)["request"],
                    })
                assert len(hva) == 3
                window = next(row for row in material_ranges(payload) if needle in row["text"])
                refs["hva_basis"] = window["source_ref"]
                refs["hva_text"] = window["text"]
                return tools_reply("report", {
                    "status": status, "rationale": rationale, "basis_refs": [refs["hva_basis"]],
                    **({"unresolved": ["Whether FROM-ISP is attached to the investigated ingress peer."]}
                       if open_question else {}),
                })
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
                if open_question:
                    assert report["unresolved"] == ["Whether FROM-ISP is attached to the investigated ingress peer."]
                    return tools_reply("inspect_evidence", {
                        "request": inspect_stdout(refs["source"], needle)["request"],
                    })
                return tools_reply("revise_hypothesis", {
                    "ref": refs["hypothesis"], "status": status, "rationale": rationale,
                    "report_refs": [refs["report"]],
                })
            if len(gda) == 4:
                [hypothesis_node] = [
                    node for node in payload["context_pack"]["cognition_graph"]["nodes"]
                    if node["ref"] == refs["hypothesis"]
                ]
                if open_question:
                    assert hypothesis_node["status"] == "UNASSESSED"
                    assert hypothesis_node["version"] == 1
                    window = next(row for row in material_ranges(payload) if needle in row["text"])
                    assert window["source_ref"].removeprefix("receipt:") != refs["hva_basis"].removeprefix("receipt:")
                    return tools_reply("respond", {
                        "decision": "partial", "summary": "A local FROM-ISP sequence exists.",
                        "basis": [window["evidence_ref"]],
                        "unresolved": ["Whether the investigated peer actually uses FROM-ISP."],
                        "limitations": ["No independent conclusion about the route-loss mechanism."],
                    })
                assert hypothesis_node["status"] == status and hypothesis_node["version"] == 1
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(refs["source"], needle)["request"],
                })
            if len(gda) == 5:
                refs["gda_span"] = next(
                    row["evidence_ref"] for row in material_ranges(payload)
                    if needle in row["text"]
                )
                bound = next(
                    row["version_ref"] for row in payload["context_pack"]["epistemic_state"]["hypotheses"]
                    if row["ref"] == refs["hypothesis"]
                )
                return tools_reply("conclude", {
                    "selected_hypotheses": [bound], "report_refs": [refs["report"]],
                    "anchors": [{
                        "hypothesis_ref": bound, "kind": "CONFIGURATION", "device": "CE",
                        "localization": LOCALIZATION, "evidence_ref": refs["raw"],
                        "span_ref": refs["gda_span"], "entry": needle, "object": "FROM-ISP",
                        "contribution": "The ingress action applies to the destination route.",
                    }],
                    "causal_adequacy": {"rationale": rationale, "evidence_refs": [refs["gda_span"]]},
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
        config = CONFIG.replace("route-map FROM-ISP deny 5", needle)
        if open_question:
            config = config.replace(
                "neighbor 192.0.2.6 route-map FROM-ISP in",
                "neighbor 192.0.2.6 description established-session",
            )
        with monkeypatch.context() as patch:
            result, store = await run_case(path, patch, provider, config=config)
        (path / "events.json").write_text(json.dumps(result.diagnosis_trace, indent=2))
        if errors:
            raise errors[0]
        with store.transaction(write=False) as tx:
            [pointer] = [event["payload"] for event in tx.diagnosis_events(result.case_id)
                         if event["kind"] == "verification_report"]
            report = committed_report(tx, result.case_id, pointer).model_dump(mode="json")
        assert report["conclusion"] == status
        assert report["basis_refs"] == [stored_material(store, result.case_id)[refs["hva_basis"]]]
        if open_question:
            assert result.diagnostic_decision == "partial"
            assert not result.diagnosis_result.proposal.report_refs
            assert not events(result, "hypothesis_revised")
            assert result.diagnosis_result.basis_bindings[0].reference.startswith("span:")
        assert len(events(result, "verification_read")) == 1
        pack = gda[1]["context_pack"]
        candidates = pack["epistemic_state"]["hypotheses"]
        assert len(candidates) == 2 and all(row.get("evidence_assessment") is None for row in candidates)
        assert not pack.get("materials")
        assert not pack.get("evidence_summary")
        return (
            result.status, [
                {key: row[key] for key in ("mechanism", "rationale", "fault_targets")}
                for row in candidates
            ],
            refs["hva_text"], gda[2]["feedback"],
        )

    support, refute, undetermined = (
        await branch("SUPPORTED"), await branch("REFUTED"), await branch("UNDETERMINED"),
    )
    assert support[0] == CaseStatus.COMPLETED and refute[0] == CaseStatus.ABSTAINED
    assert support[1] == refute[1] == undetermined[1]
    assert undetermined[0] == CaseStatus.COMPLETED and "permit 90" in undetermined[2]
    assert "route-map FROM-ISP in" not in undetermined[2]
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
    assert result.status == CaseStatus.ABSTAINED
    assert result.diagnosis_result.diagnostic_decision == "abstain"
    [requested] = events(result, "verification_requested")
    assert not events(result, "verification_started")
    assert not events(result, "verification_report")
    [report] = events(result, "verification_status")
    assert "assignment_ref" not in report and "report_ref" not in report
    assert report["request_ref"] == requested["request_ref"]
    assert report["execution_outcome"] == "BLOCKED"
    assert report["stop_reason"] == "NO_AUTHORIZED_VERIFICATION_PATH"
    assert not any(row.get("report_ref") for row in events(result, "verification_report_delivered"))
    with store.transaction(write=False) as tx:
        assert any(event["kind"] == "verification_status"
                   and event["payload"]["execution_outcome"] == "BLOCKED"
                   for event in tx.diagnosis_events(result.case_id))


async def test_two_selected_mechanisms_each_require_an_independent_report(tmp_path, monkeypatch):
    mechanisms = {
        "Ingress policy denies the target prefix.": "route-map FROM-ISP deny 5",
        "The CE peer is administratively shut down.": "neighbor 192.0.2.7 shutdown",
    }
    observations, reports, hypotheses = {}, {}, {}
    verifier_turns = {}
    errors = []

    def verify(ref):
        return tools_reply("verify_open", {
            "goal": {"mode": "full_mechanism", "hypothesis": ref}, "targets": [{"device": "CE"}],
        })

    def conclude():
        return tools_reply("respond", {
            "decision": "complete", "summary": "The two configured mechanisms explain the two test symptoms.",
            "selected": [{
                "hypothesis": ref,
                "reports": [reports[ref]] if ref in reports else [],
                "anchor": {
                    "device": "CE",
                    "object": "FROM-ISP" if line.startswith("route-map") else "router bgp 65000",
                    "entry": line, "evidence": observations["span"],
                    "fault_kind": "INCORRECT",
                },
            } for mechanism, ref in hypotheses.items() for line in [mechanisms[mechanism]]],
            "basis": [observations["span"]],
            "explained_symptoms": [{
                "symptom": symptom["symptom_id"], "explanation": mechanism,
                "hypotheses": [hypotheses[mechanism]],
            } for symptom, mechanism in zip(observations["symptoms"], mechanisms, strict=True)],
        })

    general = 0

    def handle(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING | {"goal": {"symptoms": [
                {"symptom_id": "s1", "description": "The destination route on CE is missing.",
                 "object_hints": ["CE"], "symptom_type": "UNCLASSIFIED"},
                {"symptom_id": "s2", "description": "The BGP session on CE is down.",
                 "object_hints": ["CE"], "symptom_type": "NEIGHBORSHIP_FAILURE"},
            ]}})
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
            window = next(row for row in material_ranges(payload) if line in row["text"])
            return tools_reply("report", {
                "status": "SUPPORTED", "rationale": f"The assigned mechanism is supported by `{line}`.",
                "basis_refs": [window["source_ref"]],
            })

        general += 1
        pack = payload["context_pack"]
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                "purpose": "Observe the relevant configuration.",
            })
        if general == 2:
            raw = next(row for row in pack["materials"] if "evidence_id" in row)
            observations.update(source=raw["ref"], raw=raw["evidence_id"])
            return tools_reply("inspect_evidence", {
                "request": inspect_stdout(raw["ref"], "FROM-ISP")["request"],
            })
        if general == 3:
            observations["symptoms"] = pack["diagnosis_goal"]["symptoms"]
            observations["span"] = next(
                row["evidence_ref"] for row in material_ranges(payload)
                if all(line in row["text"] for line in mechanisms.values())
            )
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
            return conclude()
        assert general == 6
        assert payload["admission_feedback"]["code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
        return verify(next(ref for ref in hypotheses.values() if ref not in reports))

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        question="The destination route on CE is missing. The BGP session on CE is down.",
        config=CONFIG.replace("router bgp 65000\n", "router bgp 65000\n neighbor 192.0.2.7 shutdown\n"),
    )
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.COMPLETED, result.diagnosis_trace[-6:]
    assert len(result.diagnosis_result.anchor_bindings) == 2
    explanations = result.diagnosis_result.proposal.symptom_explanations
    assert len(explanations) == 2 and all(len(row.hypotheses) == 1 for row in explanations)
    assert {row.hypotheses[0] for row in explanations} == set(hypotheses.values())
    assert set(result.diagnosis_result.proposal.report_refs) == set(reports.values())
    assert not events(result, "verification_read")
    with store.transaction(write=False) as tx:
        persisted = [event["payload"] for event in tx.diagnosis_events(result.case_id)
                     if event["kind"] == "verification_report"]
    assert len(persisted) == 2
    assert {row["target_ref"]: row["report_ref"] for row in persisted} == reports
    assert len({row["assignment_ref"] for row in persisted}) == 2



@pytest.mark.parametrize(("retired_gda", "retired_hva"), [
    ("claim", "submit_verification_update"),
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
            assert {"hypothesize", "relate"} <= menu
            assert "claim" not in menu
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
