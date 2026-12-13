"""One offline Case through role tools, wire receipts, topology changes and durable RCA."""

from collections import Counter
from datetime import UTC, datetime

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, HVA, INSPECT, WAIT, append_observation, diagnose, proposal
from test_structural_assertions_k4 import CFG, STATE, StructuralEnvironment, SCOPING, assert_items, item, restore

from anthill.case.records import CaseStatus
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.host.policy import HostPolicy
from anthill.host.report_authority import evaluation_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest
from anthill.reasoning.graph import EpistemicState


def capture(store, name, text):
    oid = f"obs:{name}"
    request = ReadRequest(case_id=CASE, request_id=name, device="EXAMPLE",
                          operation="READ_CLI", args={"command": "show running-config"})
    now = datetime.now(UTC)
    data = text.encode()
    digest = store.raw_outputs(CASE).put(data)
    with store.transaction() as tx:
        tx.append_observation(ObservationRecord(
            observation_id=oid, request_id=name, case_id=CASE, device=request.device,
            operation=request.operation, request=request, status="SUCCEEDED",
            collected_at=now, raw_archive_status="AVAILABLE",
            payload={"config_epoch": CFG, "state_epoch": STATE, "source": "CTBENCH_STATIC_REPLAY",
                     "executed_command": "show running-config"},
            raw_output_refs=(RawOutputRef(stream="stdout", digest=digest,
                                           captured_bytes=len(data), capture_complete=True),),
        ))
        tx.append_evidence(EvidenceRecord(
            case_id=CASE, evidence_id=f"ev:{oid}:raw-cli", observation_id=oid, subject_key=oid,
            origin="OBSERVED_STATE", fact={"kind": "raw_cli", "archive_digest": digest},
            coverage=Coverage(domain="config", completeness="COMPLETE", negative_proof="OPEN_WORLD"),
            version=VersionAnchor(observed_at=now, config_epoch=CFG, state_epoch=STATE),
            parser_version="fixture",
        ))
    return restore(oid)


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
        assert "cognition" not in ctx["workbench"]
        if role == SCOPING:
            if n == 1:
                pins["scoping"] = ctx["inbound"][0]
                return [capture(store, "old", "interface eth0\n!\nend\n")]
            if n == 2:
                pins["source"] = feedback[0]["result"]["material_ref"]
                return [assert_items(item(pins["source"]))]
            if n == 3:
                [ref] = feedback[0]["result"]["assertions"][0]["refs"]
                return [("query_topology", {"mode": "GET_NODE", "node_ref": ref})]
            if n == 4:
                pins["node"] = feedback[0]["result"]["node"]["version_ref"]
                assert pins["node"] in ctx["workbench"]["material_refs"]
                return [("report", {"request_id": pins["scoping"], "content": "Interface recorded.", "references": [pins["node"]]}), WAIT]
            if n == 5:
                assert ctx["events"][0]["message"]["references"] == [pins["node"]]
                pins["scoping"] = ctx["inbound"][0]
                return [capture(store, "new", "hostname EXAMPLE\n!\nend\n")]
            if n == 6:
                return [("assert_structure", {"removals": [{
                    "ref": pins["node"], "basis_refs": [feedback[0]["result"]["material_ref"]],
                    "reason": "Interface missing from the later complete configuration.",
                }]})]
            assert n == 7 and feedback[0]["result"]["status"] == "COMMITTED", feedback
            return [("report", {"request_id": pins["scoping"], "content": "Withdrawn."}), WAIT]
        if role == HVA:
            if n == 1:
                assert ctx["events"][0]["message"]["references"] == [pins["hyp"]]
                pins["hva"] = ctx["inbound"][0]
                return [INSPECT]
            if n == 2:
                return [("evaluate_independently", {
                    "request_id": pins["hva"], "evaluation": {
                        "target_ref": pins["hyp"], "coverage": "FULL_MECHANISM", "verdict": "SUPPORTED",
                        "content": "Closed state prevents the recorded operation.", "references": [FACT],
                    },
                })]
            assert n == 3, feedback
            pins["review"] = feedback[0]["result"]["evaluation_ref"]
            return [("report", {"request_id": pins["hva"], "content": "Review complete.", "references": [pins["review"]]}), WAIT]
        assert role == GDA
        if n == 1:
            append_observation(store, epochs={"config_epoch": CFG, "state_epoch": STATE})
            return [("request", {"receiver": SCOPING, "content": "Identify interface."}), WAIT]
        if n == 2:
            assert ctx["events"][0]["message"]["references"] == [pins["node"]]
            return [("propose_hypotheses", {"hypotheses": [{
                "mechanism": "A closed state on eth0 prevents the operation.",
                "rationale": "Check state.", "fault_targets": ["EXAMPLE"], "basis_refs": [pins["node"]],
            }]}), INSPECT]
        if n == 3:
            [pins["hyp"]] = feedback[0]["result"]["hypotheses"]
            return [("request", {"receiver": HVA, "content": "Check mechanism.",
                                 "references": [pins["hyp"]]}), WAIT]
        if n == 4:
            assert ctx["events"][0]["message"]["references"] == [pins["review"]]
            return [proposal(pins["hyp"], [pins["review"]])]
        if n == 5:
            assert feedback[0]["outcome"] == "EXECUTED", feedback
            pins["proposal"] = feedback[0]["result"]
            if withdraw:
                return [("request", {"receiver": SCOPING, "content": "Recheck.",
                                     "references": [pins["node"]]}), WAIT]
        if n == 5 + int(withdraw):
            return [("finish", {"content": "Conclude.", "references": [pins["proposal"], pins["review"]]})]
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond, environment=StructuralEnvironment(), submitted=sdk, workbench_enabled=False,
                               allow_model_raw_output=True, host_policy=HostPolicy(
        readable_devices={"EXAMPLE"}, allowed_operations={"READ_CLI", "READ_LLDP_NEIGHBORS"},
        allowed_config_sections={"all"},
    ))
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        state = EpistemicState.from_events(CASE, events)
        node, version = pins["node"].split("@")
        assert any(r.source.ref == node and r.source.version == version for r in state.relations)
        assert tx.topology_at(CASE, pins["node"]).id == node
        assert (node in tx.topology(CASE).nodes) == (not withdraw)
        assert tx.span(CASE, pins["source"])
        assert evaluation_delivered(tx, CASE, tx.execution(CASE)[0], pins["review"])
        [finish] = [e for e in events if e["kind"] == "action" and e["name"] == "finish"]
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
        if withdraw:
            assert finish["outcome"] == "REJECTED" and finish["reason_code"] == "RCA_STRUCTURE_STALE", finish
            assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None
        else:
            assert finish["outcome"] == "ACCEPTED" and result.status == CaseStatus.COMPLETED
            assert result.diagnosis_result.evidence_ids == (FACT,)
            assert result.diagnosis_result.proposal.evaluation_refs == (pins["review"],)
