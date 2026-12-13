"""C1 four production-chain contract probes, not a passing C1 release gate."""
import hashlib
import json
import socket

import pytest
import test_runtime_p01 as runtime
from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.orchestration.scoping_runner import ScopingRunner
from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from ctbench_p2_inputs import user_payload
from test_r1_multihop_integration import SEED, TRANSIT, _environment, _observe
from test_realignment_p2_native_history import SEED_RAW, _user_field


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["same", "wider_background", "open", "unauthorized", "unproven", "forced"])
async def test_c1_authority_contract(tmp_path, monkeypatch, scenario):
    from anthill.diagnosis.scoping.agent import ModelScopingAgent

    agents = []
    propose = ModelScopingAgent.propose_tools

    async def track_agent(self, *args, **kwargs):
        agents.append(self)
        return await propose(self, *args, **kwargs)

    monkeypatch.setattr(ModelScopingAgent, "propose_tools", track_agent)
    marker = "SYNTHETIC-AUTHORITY-88"
    opaque = "UNVERIFIABLE-CLAUSE-621"
    child = TRANSIT[0]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("No external DNS"))
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: _environment({
        SEED: SEED_RAW + "\n" + marker + "\n", child: "Synthetic authorized transit.\n",
    }))
    steps, errors, frames = [], [], []
    origin = None
    formal = []
    if scenario == "unauthorized":
        original = ScopingRunner.delegation_source_allowed
        monkeypatch.setattr(ScopingRunner, "delegation_source_allowed",
                            lambda self, row: row.device != SEED and original(self, row))
    if scenario == "unproven":
        confirm = TurnAdmissionService.note_general_delivery
        def lose_proof(self, *args, **kwargs):
            confirm(self, *args, **kwargs)
            self.session.general_disclosures.clear()
        monkeypatch.setattr(TurnAdmissionService, "note_general_delivery", lose_proof)


    def provider(request):
        nonlocal origin
        try:
            assert request.url.host == "fixture.invalid"
            body = json.loads(request.content)
            if "tools" not in body:
                return runtime.completion(content={
                    "goal": {"symptoms": [{"symptom_id": "s", "description": "Unreachable destination",
                                           "object_hints": [SEED]}]}, "seed_hints": [SEED],
                })
            m = body["messages"]
            payload = user_payload(body)
            if m[0]["content"].startswith("# Scoping Agent"):
                role = "initial" if _user_field(m, payload, "mode") == "INITIAL_SCOPE" else "directed"
            else:
                role = "gda"
            steps.append(role)
            windows = material_ranges(payload)
            if role == "initial":
                if steps.count(role) == 1:
                    return runtime.tools_reply(*_observe(SEED))
                ref = next(row["evidence_ref"] for row in windows if row.get("evidence_ref"))
                return runtime.tools_reply("handoff", {
                    "handoff_readiness": "PARTIAL",
                    "network_context": [{
                        "statement": "One local view is available.", "epistemic_status": "OBSERVED",
                        "source_refs": [ref],
                    }],
                })
            if role == "gda" and steps.count(role) == 1:
                origin = next(row["ref"] for row in windows if marker in row.get("text", ""))
                return runtime.tools_reply("request_discovery", {
                    "question": "Which attachment serves this transit?",
                    "purpose": "Verify the structural dependency.",
                    "focus_devices": [SEED, child] if scenario == "same" else (
                        [] if scenario == "open" else [child]
                    ),
                    **({"question": marker} if scenario in {"unauthorized", "unproven"} else {}),
                })
            if role == "directed":
                prior = payload["prior_role_interactions"]
                assert [row["tool"] for row in prior] == ["observe", "handoff"]
                assert prior[-1]["status"] == "VALIDATED"
                assert marker not in str(prior)
                scope = payload["context_pack"]["authorized_investigation"]
                summary = {"body_sha": hashlib.sha256(request.content).hexdigest(),
                           "scope_devices": sorted(scope["network_read_operations_by_device"]),
                           "source_in_structured_windows": any(marker in row.get("text", "") for row in windows),
                           "marker_in_wire": marker in json.dumps(payload),
                           "opaque_in_wire": opaque in json.dumps(payload)}
                frames.append(summary)
                turn = steps.count(role)
                assert scenario not in {"unauthorized", "unproven"}  # No child SDK is allowed.
                assert payload["scoping_request"]["question"] == "Which attachment serves this transit?"
                if scenario == "forced":
                    return runtime.tools_reply("report", {"answer_status": "invalid"})
                if turn == 1:
                    return runtime.tools_reply(*_observe(SEED))
                refs = [row["evidence_ref"] for row in windows if row.get("evidence_ref")]
                assert refs
                return runtime.tools_reply("report", {
                    "answer_status": "PARTIAL",
                    "network_context": [{
                        "statement": "The seed-side structural observation is available.",
                        "epistemic_status": "OBSERVED", "source_refs": refs[:1],
                    }],
                })
            reports = payload["context_pack"].get("directed_scoping_reports")
            assert payload["context_pack"].get("initial_handoff")
            if scenario not in {"unauthorized", "unproven", "forced"}:
                assert reports
                formal.extend(reports)
            else:
                assert not reports
            return runtime.tools_reply("respond", {"decision": "abstain", "summary": "Control only."})
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(SEED, child), operations={READ_CLI},
        first_action_batch=True, scoping_limits=ScopingLimits(max_calls=2, max_reads=1, case_reserve=()),
        delegated_scoping_limits=ScopingLimits(max_calls=4, max_reads=1, case_reserve=()),
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.EVIDENCE_ACCESS: 30,
                BudgetResource.ARCHIVE_SCAN_BYTES: 8 * 1024 * 1024},
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert len(agents) == steps.count("initial") + steps.count("directed")
    assert agents and all(agent is agents[0] for agent in agents)
    with store.transaction(write=False) as tx:
        results = tx.scoping_results(result.case_id)
        observations = [row.device for row in tx.observations(result.case_id)]
        timeline = tx.diagnosis_events(result.case_id)
    if scenario in {"unauthorized", "unproven"}:
        assert not frames and len(results) == 1
        assert "SCOPING_REQUEST_DISCLOSURE_UNPROVEN" in json.dumps(timeline)
        assert observations == [SEED]
        assert not runtime.events(result, "scoping_report_delivered")
        return
    assert frames, result.termination
    assert frames[0]["source_in_structured_windows"]
    [initial, directed] = results
    rejected = [row.get("code") for row in runtime.events(result, "scoping_tool_result")
                if row.get("status") == "REJECTED" and row["delegation_id"] == directed.delegation_id]
    assert all(row["scope_devices"] == sorted((SEED, child)) for row in frames), frames
    assert directed.physical_reads == 0 and observations == [SEED]
    if scenario == "forced":
        assert directed.request_ref and not directed.communication_ref
        assert not runtime.events(result, "scoping_report_delivered")
        return
    assert not rejected
    accepted = [x for x in runtime.events(result, "scoping_read_admitted")
                if x["delegation_id"] == directed.delegation_id]
    assert len(accepted) == 1 and accepted[0]["request"]["device"] == SEED
    [report] = formal
    assert report["primitive"] == "REPORT"
    assert report["correlation_ref"] == directed.request_ref
    assert report["message_id"] == directed.communication_ref
    assert not directed.local_payload
    assert len(runtime.events(result, "scoping_report_delivered")) == 1
    import sqlite3
    with sqlite3.connect(store.path) as db:
        assert sorted(x[0] for x in db.execute("select primitive from communication_envelopes")) == [
            "HANDOFF", "REPORT", "REQUEST",
        ]
    [new] = [x for x in runtime.events(result, "evidence_window_delivered")
             if x["actor"].endswith(directed.delegation_id)]
    assert all(x["receipt_id"] != new["receipt_id"] for x in runtime.events(result, "evidence_window_delivered")
               if x["actor"] != new["actor"])
    (tmp_path / "authority-probe.json").write_text(json.dumps({
        "admitted": [x for x in runtime.events(result, "scoping_read_admitted")
                     if x["delegation_id"] == directed.delegation_id],
        "child_reads": directed.physical_reads,
        "scenario": scenario, "frames": frames, "observations": observations, "rejected": rejected,
        "directed_outcome": directed.outcome, "initial_reads": initial.physical_reads,
        "directed_result": directed.model_dump(mode="json"),
    }))
