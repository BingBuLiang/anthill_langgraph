"""Controlled Scoping-to-diagnosis handoff and actor-specific raw evidence checks."""

from test_initial_scoping_handoff import BGP_READ, CLI, EMPTY_TURN, RAW, Model, run
from test_p4_a_2_vertical_slices import event_rows

import anthill.case.orchestration.scoping_runner as scoping_runner
from anthill.case.orchestration.dynamic_scoping import InitialScopingLimits
from anthill.contracts.claims import ObjectRef


async def test_origin_loc_rib_handoff_delivers_general_receipt(tmp_path, monkeypatch, fake_docker):
    from test_diagnose_entry import inspect_row, scenario, write_dotenv

    from anthill.case.application import VerificationCaseApplication
    from anthill.case.policies.resolution import HostPolicy
    from anthill.case.sqlite_store import SQLiteDomainStore
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.enums import CaseStatus
    from anthill.network.capabilities import READ_BGP_ROUTE
    from anthill.network.environment import LabEnvironment

    raw = '{"prefix":"203.0.113.0/24","paths":[{"valid":true,"bestpath":true}]}'

    class OriginModel(Model):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                from gda_fixtures import validate_scripted_turn
                return validate_scripted_turn(schema, payload, {
                    "goal": {"symptoms": [{"symptom_id": "sym-1", "description": "Route", "object_hints": ["ORIGIN"]}]},
                    "scope_prior": {"observation_targets": ["ORIGIN"], "protocol_domains": []},
                })
            return await super().propose(role, instructions, payload, schema)

    def inspect_origin(payload):
        assert any(row["text"] == raw for row in payload["previously_delivered_windows"])
        observation = payload["context_pack"]["scoping_result"]["observation_refs"][0]
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "read", "observation_ids": [observation], "stream": "stdout", "line": 1,
        }}}

    def finish_general(payload):
        assert payload["context_pack"]["evidence_access_feedback"]["windows"][0]["text"] == raw
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "Further investigation needed."}}

    def finish(payload):
        evidence = payload["context_pack"]["evidence_summary"][0]
        return {"return_result": {"evidence_refs": [evidence["evidence_id"]],
            "observation_refs": [evidence["observation_id"]], "summary": "Origin Loc-RIB observed."}}

    model = OriginModel([{"read_network": {"device": "ORIGIN", "operation": READ_BGP_ROUTE,
        "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
        "args": {"prefix": "203.0.113.0/24"}, "purpose": "Inspect Loc-RIB"}}, finish],
        [inspect_origin, finish_general])
    data = scenario(present=False)
    data["inspect"] = {"stdout": inspect_row("origin")}
    data["exec"] = {"stdout": raw}
    fake_docker.configure(data)
    env = LabEnvironment.from_env(dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary))
    app = VerificationCaseApplication(environment=env, domain_store=SQLiteDomainStore(tmp_path / "origin.db"),
        model_factory=lambda _: model, host_policy=HostPolicy(readable_devices=frozenset({"ORIGIN"}),
        allowed_operations=frozenset({READ_BGP_ROUTE})), discovery_reads=2, initial_scoping=InitialScopingLimits(),
        allow_model_raw_output=True)
    result = await app.start(StartDiagnosisCommand(case_id="case:origin", scenario_id="origin-test",
        question="Is 203.0.113.0/24 in the ORIGIN Loc-RIB?", requested_read_devices=("ORIGIN",)))
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    deliveries = event_rows(result, "evidence_window_delivered")
    scoping = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    general = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert scoping and general and scoping[0]["receipt_id"] != general[0]["receipt_id"]
    assert not event_rows(result, "diagnosis_turn_rejected")


async def test_handoff_preserves_bounded_snapshot_objects_without_relations(
    tmp_path, monkeypatch, fake_docker,
):
    original = scoping_runner.build_scoping_result
    objects = tuple(ObjectRef.model_validate({
        "object_type": "DEVICE", "identity": {"device": f"LEAD-{i}"},
    }) for i in range(35))

    def result_with_independent_objects(**kwargs):
        result = original(**kwargs)
        return result.model_copy(update={"discovered_objects": objects})

    monkeypatch.setattr(scoping_runner, "build_scoping_result", result_with_independent_objects)
    model = Model([{"read_network": BGP_READ}, {"return_result": {
        "summary": "A peer lead was observed.", "unresolved": ["Peer identity"],
        "suggested_next_steps": ["Verify the peer."],
    }}])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model)
    scoping = model.first_gda["context_pack"]["scoping_result"]
    assert scoping["discovered_objects"] == [obj.model_dump(mode="json") for obj in objects[:32]]
    assert scoping["omitted_discovered_objects"] == 3
    assert scoping["summary"] == "A peer lead was observed."
    assert scoping["unresolved"] == ["Peer identity"]
    assert scoping["suggested_next_steps"] == ["Verify the peer."]
    assert "references are indexes" in scoping["limitations"][-1]
    assert event_rows(result, "scoping_result")


async def test_scoping_raw_automatically_delivered_before_general_citation(
    tmp_path, monkeypatch, fake_docker,
):
    def scoping_finish(payload):
        evidence = payload["context_pack"]["evidence_summary"][0]
        return {"return_result": {"evidence_refs": [evidence["evidence_id"]],
                "summary": "Observed local adjacency.", "unresolved": ["Remote side"]}}

    def cite_delivered(payload):
        assert any(row["text"] == RAW for row in payload["previously_delivered_windows"])
        evidence = payload["context_pack"]["scoping_result"]["evidence_refs"][0]
        return {"hypotheses": [{"ref": "hyp:ospf", "mechanism": "Adjacency is incomplete",
            "rationale": "The peer state may explain the symptom.", "supports": [{
                "meaning": "The adjacency is incomplete.", "basis_ids": [evidence],
            }]}], "critical_unknowns": [],
            "action": {"kind": "ABSTAIN", "reason": "Remote side is unknown."}}

    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
                   scoping_finish], [cite_delivered])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, protocol="ospf")
    assert not event_rows(result, "diagnosis_turn_rejected")
    deliveries = event_rows(result, "evidence_window_delivered")
    child = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    general = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert child and general and child[0]["receipt_id"] != general[0]["receipt_id"]


async def test_handoff_denied_raw_does_not_authorize_evidence_citation(
    tmp_path, monkeypatch, fake_docker,
):
    def finish_scoping(payload):
        evidence = payload["context_pack"]["evidence_summary"][0]
        return {"return_result": {"evidence_refs": [evidence["evidence_id"]],
            "summary": "Local adjacency observed.", "unresolved": ["Remote side"]}}

    def cite_undelivered(payload):
        assert not payload.get("previously_delivered_windows")
        evidence = payload["context_pack"]["scoping_result"]["evidence_refs"][0]
        return {"hypotheses": [{"ref": "hyp:ospf", "mechanism": "Adjacency is incomplete",
            "rationale": "The peer state may explain the symptom.", "supports": [{
                "meaning": "The adjacency is incomplete.", "basis_ids": [evidence],
            }]}], "action": {"kind": "ABSTAIN", "reason": "Remote side is unknown."}}

    def stop(payload):
        assert payload["admission_feedback"]["code"] == "INVALID_HYPOTHESIS_BASIS"
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "Raw access denied."}}

    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
                   finish_scoping], [cite_undelivered, stop])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model,
                             protocol="ospf", raw_allowed=False)
    rejected = event_rows(result, "diagnosis_turn_rejected")
    assert len(rejected) == 1 and "INVALID_HYPOTHESIS_BASIS" in rejected[0]["reason"]
    assert not event_rows(result, "evidence_window_delivered")
