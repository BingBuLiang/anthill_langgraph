"""Archive restoration is metered, bounded per performer and never broadcasts raw text."""

import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from test_p30_nested_resource_budget import DEVICE, SCOPE, delegate, reported
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.resources import BudgetResource as Budget
from anthill.evidence.status import EvidenceOrigin
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS

FIRST = "blue-ledger"
SECOND = "amber-ledger"
BYTES = {
    FIRST: ("indigo private transcript: " + "first source line. " * 22).encode(),
    SECOND: b"copper private transcript: short line.",
}


def publish_archives(store):
    raw = store.raw_outputs(CASE)
    with store.transaction() as tx:
        for identity, content in BYTES.items():
            request = ReadRequest(case_id=CASE, request_id=identity, device=DEVICE,
                                  operation=READ_LLDP_NEIGHBORS)
            now = datetime.now(UTC)
            tx.append_observation(ObservationRecord(
                case_id=CASE, observation_id=identity, request_id=identity, device=DEVICE,
                operation=request.operation, status="SUCCEEDED", request=request,
                collected_at=now, raw_archive_status="AVAILABLE",
                raw_output_refs=(RawOutputRef(stream="stdout", digest=raw.put(content),
                                              captured_bytes=len(content)),),
            ))
            tx.append_evidence(EvidenceRecord(
                case_id=CASE, observation_id=identity, evidence_id=f"ev:{identity}:raw-cli",
                subject_key=f"{DEVICE}/{identity}", fact={"kind": "archived-fixture"},
                coverage=Coverage(domain="fixture", completeness="COMPLETE",
                                  negative_proof="CLOSED_WORLD"),
                version=VersionAnchor(observed_at=now), origin=EvidenceOrigin.OBSERVED_STATE,
                parser_version="raw-cli-v1",
            ))


@pytest.mark.parametrize("local_cap", [None, 64, 800])
async def test_nested_archive_limit_is_local_and_fails_closed(tmp_path, monkeypatch, local_cap):
    store = SQLiteDomainStore(tmp_path / "archives.db")
    package = AgentRoleRegistry.from_package()
    roles = AgentRoleRegistry([
        replace(package.get(key), delegated_limits=(
            {"model_raw_bytes": local_cap} if local_cap is not None else {}
        )) if key == SCOPE else package.get(key)
        for key in package.ids()
    ])
    turns = Counter()
    requests = {}
    actors = {}
    allow_first = local_cap != 64
    accepted = [FIRST, SECOND] if allow_first else [SECOND]

    def respond(ctx):
        capability, actor = ctx["capability"], ctx["instance_handle"]
        actors[capability] = actor
        turns[capability] += 1
        n = turns[capability]
        workbench = json.dumps(ctx["workbench"])
        if capability in {GDA, HVA}:
            assert all(raw.decode() not in workbench for raw in BYTES.values())
        if capability == GDA and n == 1:
            publish_archives(store)
            return [delegate(HVA), WAIT]
        if capability == HVA:
            if n == 1:
                return [delegate(SCOPE, FIRST), delegate(SCOPE, SECOND), WAIT]
            if reported(ctx) and not ctx["outbound"]:
                return [("report", {"request_id": ctx["inbound"][0],
                                    "content": "Both archival checks closed."}), WAIT]
        if capability == SCOPE:
            if n == 1:
                requests.update({
                    event["message"]["content"]: event["message"]["message_id"]
                    for event in ctx["events"]
                    if event.get("message", {}).get("primitive") == "REQUEST"
                })
                assert set(requests) == set(BYTES)
                assert set(ctx["inbound"]) == set(requests.values())
                assert all(raw.decode() not in workbench for raw in BYTES.values())
                return [("restore_evidence", {"observation_ids": [oid]}) for oid in BYTES]
            [first, second] = ctx["workbench"]["feedback"]
            if not allow_first:
                assert first.get("reason_code") == "BUDGET_EXHAUSTED"
                assert BYTES[FIRST].decode() not in workbench
            else:
                assert first["result"]["text"] == BYTES[FIRST].decode()
            assert second["result"]["text"] == BYTES[SECOND].decode()
            return [("report", {"request_id": ref, "content": "Archive check closed."})
                    for ref in requests.values()] + [WAIT]
        return [WAIT]

    raw = sum(len(BYTES[name]) for name in accepted)
    result, wires = await diagnose(
        store, monkeypatch, respond, roles=roles, allow_model_raw_output=True,
    )
    assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert turns[SCOPE] == 2
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used[Budget.ARCHIVE_SCAN_BYTES] == raw
        assert ledger.used[Budget.MODEL_RAW_BYTES] == raw
        assert ledger.used[Budget.EVIDENCE_ACCESS] == len(accepted)
        assert ledger.used.get(Budget.NETWORK_READ, 0) == 0
        assert not ledger.reservations
        spans = tx.spans(CASE)
        assert {span.observation_id for span in spans} == set(accepted)
        assert {span.retained_by for span in spans} == {actors[SCOPE]}
        closed = {row["request_id"] for row in tx.diagnosis_events(CASE)
                  if row["kind"] == "closed" and row["outcome"] == "REPORTED"}
        assert len(closed) == 3 and set(requests.values()) < closed
    assert all(raw.decode() not in json.dumps(wire) for raw in BYTES.values() for wire in wires
               if wire["capability"] != SCOPE)
