"""Independent verification through the native SDK, Host, and SQLite."""

import json

import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import CONFIG, LOCALIZATION, SCOPING, completion, events, run_case, tools_reply

from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.network.environment import LabEnvironment


@pytest.mark.parametrize("scenario", [
    "supported", "refuted", "premise", "revised", "stale", "forged", "commit_failed",
    "claim_basis", "wrong_target", "forged_citation", "id_only", "scope_revised", "relation_only",
])
async def test_native_report_controls_complete_rca(tmp_path, monkeypatch, scenario):
    refs = {}
    general = []
    verifier = []
    errors = []
    independent_status = {"refuted": "REFUTED", "relation_only": None}.get(scenario, "SUPPORTED")
    action = "permit" if scenario == "refuted" else "deny"
    needle = f"route-map FROM-ISP {action} 5"
    config = CONFIG.replace("route-map FROM-ISP deny 5", needle)
    rationale = (
        "The matching policy sequence permits the prefix, contradicting the inferred rejection."
        if scenario == "refuted"
        else "The inbound policy matches the destination prefix on the relevant peer and rejects it."
    )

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
                if scenario in {"claim_basis", "commit_failed"}:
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
            if scenario in {"claim_basis", "commit_failed"}:
                assert len(verifier) == 3
                [claim] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                           if row["kind"] == "claim"]
                refs["claim"] = claim["ref"]
            if scenario == "relation_only":
                assert len(verifier) == 3
                return tools_reply("report", {
                    "status": None, "rationale": "The policy action is present. I did not assess its causal role.",
                })
            return tools_reply("report", {
                "status": independent_status, "rationale": rationale,
                "basis_refs": [refs.get("claim", refs["hva_receipt"])],
            })

        general.append(payload)
        turn = len(general)
        pack = payload["context_pack"]
        if turn == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read policy configuration.",
            })
        if turn == 2:
            raw = next(row for row in pack["evidence_summary"] if row["fact"]["kind"] == "raw_cli")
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
            if scenario == "wrong_target":
                hypotheses.append({
                    "mechanism": "A different mechanism explains the missing route.",
                    "rationale": "Keep a second candidate mechanism.",
                    "fault_targets": ["CE"],
                })
            return tools_reply("propose_hypotheses", {"hypotheses": hypotheses})
        if turn == 4:
            node, *others = pack["epistemic_state"]["hypotheses"]
            if scenario == "wrong_target":
                [other] = others
                refs["wrong_target"] = other["ref"]
            refs["hypothesis"] = node["ref"]
            assert "read_network" not in tools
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
                assert "read_network" not in tools and set(report) == {"goal_id", "report_ref"}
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
                "candidate_domains": [{"domain": "L2_CONNECTIVITY", "related_symptom_indices": [0],
                                       "rationale": "Consider competing path explanations."}],
                "rationale": "Expand the set of investigation directions.",
            })
        if turn == (7 if scenario == "scope_revised" else 6):
            assert ("read_network" in tools) is (scenario != "id_only")
            if scenario == "scope_revised":
                readiness = payload["decision_input"]["conclusion_readiness"][refs["hypothesis"]]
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
                "explained_symptoms": ["s1"],
            })
        assert turn == (8 if scenario == "scope_revised" else 7)
        assert payload["admission_feedback"]["code"] in {
            "RCA_INDEPENDENT_HVA_REPORT_REQUIRED", "RCA_CONTESTED_MECHANISM",
            "REASONING_CONTEXT_CHANGED", "EVIDENCE_STALE",
        }
        return tools_reply("abstain", {"reason": "Independent support for the selected mechanism is absent."})

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider, config=config)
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
    assert len(deliveries) == int(scenario != "id_only")
    assert report["report_ref"] == refs["report"]
    if deliveries:
        assert deliveries[0]["report_ref"] == report["report_ref"]
    assert report["assignment_ref"] == events(result, "verification_started")[0]["assignment_ref"]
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
    if scenario in {"supported", "forged", "claim_basis"}:
        assert result.status == CaseStatus.COMPLETED, result.rendered_answer
        assert result.diagnosis_result.proposal.report_refs == (refs["report"],)
        assert result.diagnosis_result.anchor_bindings[refs["hypothesis"]].span is not None
    else:
        assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
        assert result.diagnosis_result is None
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
                    raw = next(row for row in payload["context"]["evidence_summary"]
                               if row["fact"]["kind"] == "raw_cli")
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
                }]})
            if len(gda) == 2:
                [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
                refs["hypothesis"] = hypothesis["ref"]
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
                    if node["kind"] == "hypothesis"
                ]
                assert hypothesis_node["status"] == status and hypothesis_node["version"] == 1
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(refs["source"], needle)["request"],
                })
            if len(gda) == 5:
                return tools_reply("conclude", {
                    "selected_hypotheses": [refs["hypothesis"]], "report_refs": [refs["report"]],
                    "anchors": [{
                        "hypothesis_ref": refs["hypothesis"], "kind": "CONFIGURATION", "device": "CE",
                        "localization": LOCALIZATION, "evidence_ref": refs["raw"],
                        "span_ref": {"source": refs["source"], "quote": needle},
                        "contribution": "The ingress action applies to the destination route.",
                    }],
                    "causal_adequacy": {"rationale": rationale, "evidence_refs": [refs["raw"]]},
                    "explained_symptoms": ["s1"],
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
        [candidate] = pack["epistemic_state"]["hypotheses"]
        assert not pack.get("observation_summary")
        assert not pack.get("evidence_summary")
        return (
            result.status, {key: candidate[key] for key in ("mechanism", "rationale", "fault_targets")},
            refs["hva_text"], gda[2]["feedback"],
        )

    support, refute = await branch("SUPPORTED"), await branch("REFUTED")
    assert support[0] == CaseStatus.COMPLETED and refute[0] == CaseStatus.ABSTAINED
    assert support[1] == refute[1]
    assert "deny 5" in support[2] and "permit 5" in refute[2]
    assert support[3]["status"] != refute[3]["status"] and support[3]["rationale"] != refute[3]["rationale"]


async def test_accepted_formal_goal_with_no_budget_is_blocked_without_handoff(tmp_path, monkeypatch):
    general = []
    errors = []

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        assert not messages[0]["content"].startswith("# Hypothesis Verification Agent")
        payload = json.loads(messages[-1]["content"])
        general.append(payload)
        tools = {row["function"]["name"] for row in wire["tools"]}
        if len(general) == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The selected route is absent.", "rationale": "Check the local routing state.",
                "fault_targets": ["CE"],
            }]})
        if len(general) == 2:
            assert "verify_formal" in tools
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify_formal", {
                "goal": {"mode": "premise", "question": "Check the selected route.",
                         "related_hypotheses": [hypothesis["ref"]]},
                "targets": [{"device": "CE", "prefix": "10.10.10.0/24",
                             "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"}],
                "requested_operation": "READ_BGP_ROUTE",
            })
        assert len(general) == 3
        assert payload["feedback"]["execution_outcome"] == "BLOCKED"
        assert "read_network" not in tools
        return tools_reply("abstain", {"reason": "No formal verification budget remains."})

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource.VERIFY_STEP: 0},
    )
    if errors:
        raise errors[0]
    [requested] = events(result, "verification_requested")
    assert not events(result, "verification_started")
    [report] = events(result, "verification_report")
    assert report["goal_id"] == requested["goal_id"]
    assert report["execution_outcome"] == "BLOCKED" and report["report_ref"] is None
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
            "explained_symptoms": ["s1"],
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
            raw = next(row for row in pack["evidence_summary"] if row["fact"]["kind"] == "raw_cli")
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


async def test_current_full_refutation_requires_an_independent_review(tmp_path, monkeypatch):
    from test_runtime_p01 import READ_ROUTE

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
        return tools_reply("verify_open", {
            "goal": {"mode": "full_mechanism", "hypothesis": refs["hyp"]},
            "targets": [{"device": "CE"}],
            "cli_reads": [{"device": "CE", "command": "show running-config bgpd"}],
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
            }, "explained_symptoms": ["s1"],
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
                raw = next(row for row in payload["context"]["evidence_summary"]
                           if row["fact"]["kind"] == "raw_cli"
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
            [route] = pack["evidence_summary"]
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
            assert payload["feedback"]["status"] == "REFUTED"
            refs["refute"] = payload["feedback"]["report_ref"]
            return conclude(refs["support"])
        if turns == 7:
            assert payload["admission_feedback"]["code"] == "RCA_CONTESTED_MECHANISM"
            return verify()
        assert turns == 8
        verdict = payload["feedback"]
        assert verdict["reviewed_report_refs"] == [refs["refute"]]
        return conclude(verdict["report_ref"])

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
    assert [report["conclusion"] for report in reports] == ["SUPPORTED", "REFUTED", "SUPPORTED"]
    assert len({report["basis_refs"][0] for report in reports}) == 3
    assert reports[-1]["reviewed_report_refs"] == [reports[1]["report_ref"]]
    assert result.diagnosis_result.proposal.report_refs == (reports[-1]["report_ref"],)
