"""Exercise the P2-C function contract through the SDK, Case, and SQLite."""

import json

from native_tool_fixture import stored_material
import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply
from test_runtime_p2a import CLI, HYPOTHESIS

from gda_fixtures import sdk_feedback

from anthill.contracts.communication import CommunicationAction
from anthill.workbench.projection import material_ranges
from anthill.case.application import VerificationCaseApplication
from anthill.contracts.enums import BudgetResource, CaseStatus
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
        refs, issue = review_reasoning(delta, revision, required_stop(), ("seed", "reasoning"))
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
        await verify_hypothesis(CommunicationAction(invocation="seed", call_id="goal"))
        return DiagnosisStop("ABSTAIN", "Fixture stops after the HVA report.")

    monkeypatch.setattr(VerificationCaseApplication, "_interpret", interpret_without_model)
    monkeypatch.setattr(GeneralDiagnosisAgent, "run", submit_fixed_goal)


async def run_independent_hva(tmp_path, monkeypatch, provider=None, *, model_factory=None, quotas=None,
                              verification_research=None):
    def verification(refs):
        return {
            "goal": {"mode": "premise", "question": "Is eth0 listed on CE?",
                     "related_hypotheses": [refs[HYPOTHESIS["ref"]]]},
            "targets": [{"device": CLI["device"]}],
        }

    prepare_independent_hva(monkeypatch, {"hypotheses": [HYPOTHESIS]}, verification)
    return await run_case(
        tmp_path, monkeypatch, provider, model_factory=model_factory, operations={"READ_CLI"},
        question="CE cannot reach 10.10.10.1 via eth0.", quotas=quotas, verification_research=verification_research,
    )



@pytest.mark.parametrize("mode", ["correct", "budget", "no_change"])
async def test_rejections_preserve_investigation_until_budget_boundary(tmp_path, monkeypatch, mode):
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
            assert "observe" in payload["available_tools"] and not payload.get("closing_reason")
            assert feedback["status"] == "REJECTED"
            assert "REPORT_EVIDENCE_BASIS_REQUIRED" in feedback["codes"]
            return tools_reply("report", unknown)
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
    result, _ = await run_independent_hva(
        tmp_path, monkeypatch, provider, quotas=quota, verification_research=False if mode == "budget" else None,
    )
    if errors:
        raise errors[0]
    updates = [row for row in events(result, "verification_action_result")
               if row["action_kind"] == "SUBMIT_CLAIMS"]
    if mode == "budget":
        assert not events(result, "verification_report")
        [report] = events(result, "verification_interrupted")
        assert requests == ["INVESTIGATION", "INVESTIGATION", "CLOSING"] and report["primitive"] == "STATUS"
        assert report["stop_reason"] == "BUDGET_EXCEEDED"
    else:
        [report] = events(result, "verification_report")
        assert len(requests) == 4
        assert report["execution_outcome"] == "COMPLETED"
        assert report["conclusion"] == "UNDETERMINED"
        assert events(result, "verification_report_available")
    if mode == "correct":
        assert requests == ["INVESTIGATION"] * 4
    if mode == "no_change":
        assert [row["outcome"] for row in updates] == ["COMMITTED", "NO_CHANGE", "NO_CHANGE"]



@pytest.mark.usefixtures("named_reasoning_refs")
@pytest.mark.parametrize("focus,selected", [("CE", "ISP"), ("ISP", "ISP"), (None, "ISP"), ("CE", "UNAUTHORIZED"), ("ISP", "CE")])
async def test_hva_real_authority_independent_of_focus(tmp_path, monkeypatch, focus, selected):
    verifier = 0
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
            assert "request_scope" not in names and "request_scope" not in messages[0]["content"]
            assert {row["device"] for row in payload["exact_targets"]} == {"CE", "ISP"}
            assert payload["goal"].get("investigation_focus", []) == ([{"device": focus}] if focus else [])
            if selected == "CE" and verifier == 1:
                import httpx
                truncated = tools_reply("report", {"status": "REFUTED", "rationale": "TRUNCATED_PAYLOAD_SENTINEL"}).json()
                truncated["choices"][0]["finish_reason"] = "length"
                return httpx.Response(200, json=truncated)
            if verifier == (2 if selected == "CE" else 1):
                if selected == "CE":
                    assert "response_limit" in payload and "TRUNCATED_PAYLOAD_SENTINEL" not in json.dumps(messages[1:])
                assert "observe" in names
                return tools_reply("read_cli", {"request": {
                    "device": selected, "command": command,
                    "purpose": "Seek counterevidence: check the alternate route.",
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
                "target_hypotheses": [hypotheses[0]["version_ref"]], "purpose": "confirm",
                "question": "Which interface path is available?", "rationale": "Check a routing premise.",
                "focus_devices": [focus] if focus else [],
            })
        assert payload["feedback"]["status"] == "UNDETERMINED"
        return tools_reply("abstain", {"reason": "The local premise needs corroboration."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"}, devices=("CE", "ISP"),
        quotas={BudgetResource.LLM_CALL:24, BudgetResource.NETWORK_READ:12,
                BudgetResource.SCOPE_PIVOT:5},
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert verifier == (3 if selected == "CE" else 2)
    assert not events(result, "verification_scope_extended")
    [assigned] = events(result, "verification_assignment")
    assert "SCOPE_PIVOT" not in {item["resource"] for item in assigned["budget"]["quotas"]}
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    if selected == "UNAUTHORIZED":
        assert not observations
    else:
        [observation] = observations
        assert observation.request.args == {"command": command}
        assert observation.request.device == selected
    assert not budget.used.get(BudgetResource.SCOPE_PIVOT, 0)


@pytest.mark.usefixtures("named_reasoning_refs")
@pytest.mark.parametrize("change_version", [False, True])
async def test_local_claim_can_ground_a_separate_mechanism_report(tmp_path, monkeypatch, change_version):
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
                [window] = material_ranges(payload)
                basis = window["source_ref"]
                return tools_reply("submit_claims", {
                    "claims": [{
                        "ref": "local:deny", "statement": "Sequence five has a deny action.",
                        "status": "SUPPORTED", "basis_refs": [basis],
                        "rationale": "The archive shows the action.",
                    }],
                })
            if verifier == 4 and change_version:
                [previous] = payload["previous_verification_scopes"]
                assert previous["mechanism_version"] == 1
                assert payload["goal"]["mechanism_version"] == 2
                assert payload["prior_role_interactions"][-1]["tool"] == "report"
                [window] = material_ranges(payload)
                return tools_reply("report", {
                    "status": "PROVISIONAL", "basis_refs": [window["source_ref"]],
                    "rationale": "The deny entry is present but its effect on this route needs verification.",
                    "unresolved": ["Whether this route matches the policy."],
                })
            [claim] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                       if row["kind"] == "claim"]
            if verifier == 2:
                return tools_reply("relate", {"relations": [{
                    "source_ref": claim["ref"], "target_ref": "H", "relation": "GROUNDS",
                }]})
            if verifier == 4:
                prior = payload["prior_role_interactions"]
                assert prior[-1] == {"tool": "report", "status": "COMMITTED", "executed": True}
                assert all(row["tool"] != "handoff" for row in prior)
                assert material_ranges(payload)
                assert claim["ref"] == local_ref
            else:
                assert material_ranges(payload)
                assert all(w["source_ref"].removeprefix("receipt:") for w in material_ranges(payload))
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
            evidence = next(row["ref"] for row in payload["context_pack"]["materials"]
                            if "evidence_id" in row)
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:H", "mechanism": "Sequence five applies a deny action.",
                "rationale": "The configured import policy may deny the route.", "fault_targets": ["CE"],
            }]})
        if general == 4:
            [local_ref] = payload["feedback"]["basis_refs"]
            if change_version:
                [candidate] = payload["context_pack"]["epistemic_state"]["hypotheses"]
                return tools_reply("revise", {
                    "ref": candidate["version_ref"], "mechanism": "Inbound import policy denies this route.",
                    "rationale": "Narrow attribution to the inbound policy.",
                })
        if general in {3, 4 + int(change_version)}:
            [candidate] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify", {
                "target_hypotheses": [candidate["version_ref"]],
                "coverage": "premise" if general == 3 and not change_version else "full_mechanism",
                "question": "Check the import policy on CE.",
                "rationale": "Check the candidate against the authorized evidence.",
                "focus_devices": ["CE"], "reference_cues": [evidence],
            })
        return tools_reply("abstain", {"reason": "The fixture ends after two separate updates."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert verifier == 4
    first, second = events(result, "verification_report")
    assert first["coverage"] == ("FULL_MECHANISM" if change_version else "PREMISE_ONLY")
    assert second["coverage"] == "FULL_MECHANISM"
    assert first["request_ref"] != second["request_ref"]
    assert first["basis_refs"] == [local_ref] and first["conclusion"] == "SUPPORTED"
    if change_version:
        assert second["conclusion"] == "PROVISIONAL" and second["basis_refs"] != [local_ref]
    else:
        assert second["basis_refs"] == [local_ref] and second["conclusion"] == "SUPPORTED"
    assert first["observation_refs"] == second["observation_refs"]
    assert first["material"] != second["material"]
    delivered = [row for row in events(result, "evidence_window_delivered")
                 if row["actor"].startswith("assignment:")]
    assert len({row["actor"] for row in delivered}) == len({row["receipt_id"] for row in delivered}) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1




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
    assert set(report["basis_refs"]) == {stored_material(store, result.case_id)[ref] for ref in evidence_refs}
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
    assert result.status is CaseStatus.STOPPED
    assert result.diagnostic_decision is None
    receipts = sdk_feedback(requests[1]["messages"])
    assert receipts["call-0"]["code"] == "INVALID_TOOL_ARGUMENTS"
    assert receipts["call-1"]["status"] != "REJECTED"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        assert any(row["kind"] == "verification_report" and row["payload"].get("communication_ref")
                   for row in tx.diagnosis_events(result.case_id))
