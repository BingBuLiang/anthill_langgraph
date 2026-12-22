"""One offline Case through role tools, wire receipts, topology changes and durable RCA."""

from collections import Counter
from datetime import UTC, datetime

import pytest
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    RECORD_SAMPLE,
    WAIT,
    append_observation,
    diagnose,
    proposal,
)
from test_structural_assertions_k4 import (
    CFG,
    SCOPING,
    STATE,
    StructuralEnvironment,
    interface,
    record_nodes,
)

from anthill.case.records import CaseStatus
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.host.history import delivered_messages
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest
from anthill.reasoning.graph import EpistemicState


def capture(store, name, text):
    oid = f"obs:{name}"
    request = ReadRequest(case_id=CASE, request_id=name, device="EXAMPLE",
                          command="show running-config")
    now = datetime.now(UTC)
    data = text.encode()
    digest = store.raw_outputs(CASE).put(data)
    with store.transaction() as tx:
        row = tx.register_observation(ObservationRecord(
            observation_id=oid, request_id=name, case_id=CASE, device=request.device,
            operation="READ_CLI", request=request, status="SUCCEEDED",
            collected_at=now, raw_archive_status="AVAILABLE",
            payload={"config_epoch": CFG, "state_epoch": STATE, "source": "CTBENCH_STATIC_REPLAY",
                     "executed_command": "show running-config"},
            raw_output_refs=(RawOutputRef(stream="stdout", digest=digest,
                                           captured_bytes=len(data), capture_complete=True),),
        ))
    return "record_evidence", {"observation_id": row.observation_id, "line_ranges": [[1, 3]]}


@pytest.mark.parametrize("withdraw", [False, True])
async def test_complete_rca_requires_current_structure_without_workbench(tmp_path, monkeypatch, withdraw):
    store = SQLiteDomainStore(tmp_path / "rca.db")
    counts = Counter()
    pins = {}
    sdk = []
    from test_runtime_evaluation import feedback_from_wire

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        feedback = feedback_from_wire(ctx, sdk[-1])
        assert "workbench" not in ctx
        if role == SCOPING:
            if n == 1:
                pins["scoping"] = ctx["inbound"][0]
                return [capture(store, "old", "interface eth0\n!\nend\n")]
            if n == 2:
                pins["source"] = feedback[0]["result"]["evidence_refs"][0]
                return [record_nodes([pins["source"]], interface())]
            if n == 3:
                assert feedback[0]["result"]["status"] == "UPDATED"
                assert feedback[0]["result"]["nodes_changed"] == 1
                return [("query_topology", {"purpose": "Check links.", "node": interface()["id"]})]
            if n == 4:
                pins["node"] = interface()["id"]
                assert pins["node"] in ctx["projection"]["material_refs"]
                return [("report", {"request_id": pins["scoping"], "reason": "Interface recorded.", "references": [pins["node"]]}), WAIT]
            if n == 5:
                assert ctx["events"][0]["message"]["targets"] == [pins["node"]]
                pins["scoping"] = ctx["inbound"][0]
                return [capture(store, "new", "hostname EXAMPLE\n!\nend\n")]
            if n == 6:
                return [("correct_topology", {
                    "retract_nodes": [interface()["id"]], "reason": "No longer in the configuration.",
                })]
            assert n == 7 and feedback[0]["result"]["status"] == "UPDATED", feedback
            assert feedback[0]["result"]["nodes_changed"] == 1
            return [("report", {"request_id": pins["scoping"], "reason": "Withdrawn."}), WAIT]
        if role == HVA:
            if n == 1:
                assert ctx["events"][0]["message"]["hypothesis"] == pins["hyp"]
                pins["hva"] = ctx["inbound"][0]
                return [RECORD_SAMPLE]
            if n == 2:
                return [("record_claims", {"claims": [{"name":"state", "statement":"Closed.", "sources":[pins["state"]]}]})]
            if n == 3:
                return [("report", {
                    "request_id": pins["hva"], "coverage": "FULL_MECHANISM", "verdict": "SUPPORTED",
                        "reason": "Closed state prevents the recorded operation.", "references": ["C1"],
                    }), WAIT]
        assert role == GDA
        if n == 1:
            append_observation(store, epochs={"config_epoch": CFG, "state_epoch": STATE})
            return [("request", {"receiver": SCOPING, "instruction": "Identify interface."}), WAIT]
        if n == 2:
            assert ctx["events"][0]["message"]["references"] == [pins["node"]]
            return [("record_hypotheses", {"hypotheses": [{
                "mechanism": "A closed state on eth0 prevents the operation.",
                "rationale": "Check state.", "fault_targets": ["EXAMPLE"], "sources": [pins["node"]],
            }]}), RECORD_SAMPLE]
        if n == 3:
            pins["state"] = feedback[1]["result"]["evidence_refs"][0]
            [pins["hyp"]] = feedback[0]["result"]["hypotheses"]
            return [("request", {"receiver": HVA, "instruction": "Check mechanism.",
                                 "hypothesis": pins["hyp"]}), WAIT]
        if n == 4:
            pins["review"] = ctx["events"][0]["message"]["message_id"]
            name, body = proposal(pins["hyp"], [pins["review"]])
            [edge] = [row for row in ctx["projection"]["cognition"]["relations"]
                      if row["source"] == {"ref": pins["node"]}]
            assert edge["ref"] == "rel:1"
            body["relation_refs"] = [edge["ref"]]
            body["sources"] = body["locations"][0]["sources"] = [pins["state"]]
            return [(name, body)]
        if n == 5:
            assert feedback[0]["outcome"] == "EXECUTED", feedback
            pins["proposal"] = feedback[0]["result"]
            if withdraw:
                return [("request", {"receiver": SCOPING, "instruction": "Recheck.",
                                     "targets": [pins["node"]]}), WAIT]
        if n == 5 + int(withdraw):
            return [("finish_diagnosis", {"note": "Conclude.", "results": [pins["proposal"]]})]
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond, environment=StructuralEnvironment(), submitted=sdk,
                               allow_model_raw_output=True, host_policy=HostPolicy(
        readable_devices={"EXAMPLE"}, allowed_operations={"READ_CLI"},
        allowed_config_sections={"all"},
    ))
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        state = EpistemicState.from_events(CASE, events, task_id="T0")
        [source] = [r.source for r in state.relations if r.source.ref.startswith("topology:node:")]
        assert len(source.version) == 64
        assert tx.topology_at(CASE, f"{source.ref}@{source.version}").id == pins["node"]
        assert tx.topology(CASE).nodes["EXAMPLE interface eth0"].retracted == withdraw
        assert tx.span(CASE, pins["source"])
        assert (pins["review"] in dict(delivered_messages(tx, CASE, tx.execution(CASE)[0])))
        [finish] = [e for e in events if e["kind"] == "action" and e["name"] == "finish_diagnosis"]
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
        if withdraw:
            assert finish["outcome"] == "REJECTED" and finish["reason_code"] == "RCA_STRUCTURE_STALE", finish
            assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None
        else:
            assert finish["outcome"] == "ACCEPTED" and result.status == CaseStatus.COMPLETED
            assert result.diagnosis_result.evidence_ids == (pins["state"],)
            assert tuple(ref for row in result.diagnosis_result.results for refs in row.reports.values() for ref in refs) == (pins["review"],)
