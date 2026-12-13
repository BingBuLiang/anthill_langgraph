"""Archive restoration is metered, bounded per performer and never broadcasts raw text."""

import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from test_p30_nested_resource_budget import DEVICE, SCOPE, delegate, reported
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.enums import BudgetResource as Budget
from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef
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
    scopes = {}
    allow_first = local_cap != 64

    def respond(ctx):
        capability, actor = ctx["capability"], ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        if capability == GDA and n == 1:
            publish_archives(store)
            return [delegate(HVA), WAIT]
        if capability == HVA:
            if n == 1:
                return [delegate(SCOPE, FIRST), delegate(SCOPE, SECOND), WAIT]
            if reported(ctx) and not ctx["outbound"]:
                return [("report", {"content": "Both archival checks closed."})]
        if capability == SCOPE:
            if n == 1:
                [message] = [e["message"] for e in ctx["events"] if "message" in e]
                identity = scopes[actor] = message["content"]
                workbench = json.dumps(ctx["workbench"])
                assert all(raw.decode() not in workbench for raw in BYTES.values())
                return [("restore_evidence", {"observation_ids": [identity]})]
            identity = scopes[actor]
            [item] = ctx["workbench"]["feedback"]
            if identity == FIRST and not allow_first:
                assert item.get("reason_code") == "BUDGET_EXHAUSTED"
                assert "text" not in item.get("result", {})
            else:
                assert item["result"]["text"] == BYTES[identity].decode()
                other = FIRST if identity == SECOND else SECOND
                assert BYTES[other].decode() not in json.dumps(ctx["workbench"])
            return [("report", {"content": "Archive check closed."})]
        if n > 1:
            assert all(raw.decode() not in json.dumps(ctx["workbench"]) for raw in BYTES.values())
        return [WAIT]

    result, wires = await diagnose(
        store, monkeypatch, respond, roles=roles, allow_model_raw_output=True,
    )
    assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert sorted(scopes.values()) == sorted(BYTES)
    count = 2 if allow_first else 1
    raw = sum(len(BYTES[name]) for name in BYTES if allow_first or name == SECOND)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used[Budget.ARCHIVE_SCAN_BYTES] == raw
        assert ledger.used[Budget.MODEL_RAW_BYTES] == raw
        assert ledger.used[Budget.EVIDENCE_ACCESS] == count
        assert ledger.used.get(Budget.NETWORK_READ, 0) == 0
        assert not ledger.reservations
        spans = tx.spans(CASE)
        assert {span.observation_id for span in spans} == (
            set(BYTES) if allow_first else {SECOND}
        )
        assert all(scopes[span.retained_by] == span.observation_id for span in spans)
        assert len({row["request_id"] for row in tx.diagnosis_events(CASE)
                    if row["kind"] == "closed" and row["outcome"] == "REPORTED"}) == 3
    assert all(BYTES[name].decode() not in json.dumps(wire) for name in BYTES for wire in wires
               if scopes.get(wire["instance_handle"]) != name)
