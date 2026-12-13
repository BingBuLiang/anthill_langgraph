"""Offline production wire for Initial Scoping association continuity."""
import json
from argparse import Namespace

import httpx
import openai
import pytest

import test_runtime_p01 as runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from ctbench_p2_inputs import StaticReplay, user_payload
from scripts.run_ctbench import _diagnose, _initial_scoping_limits
from test_scoping_capability_p2 import ADDRESS_TABLE, CORE, CORPUS, FW, RIB


@pytest.mark.asyncio
async def test_new_address_candidate_does_not_block_historical_query_or_handoff(tmp_path, monkeypatch):
    root = CORPUS / "37"
    reads = [(CORE, RIB), (CORE, ADDRESS_TABLE), (FW, ADDRESS_TABLE)]
    replies = {
        (dev, cmd): json.dumps({
            "status": "success", "device_name": dev, "command_executed": cmd,
            "result": (root / dev / (cmd.replace(" ", "_") + ".txt")).read_text(),
        }).encode()
        for dev, cmd in reads
    }
    replay = StaticReplay(replies, devices=tuple(d.name for d in root.iterdir() if d.is_dir()),
                          question_number=37)
    wire, failures, sent_association = [], [], []
    query = ("explore", {"mode": "FIND_ADDRESS", "address": "10.1.200.5"})
    port = {"device": FW, "name": "Eth-Trunk3"}

    def read(device, command):
        return ("observe", {"device": device.upper(), "command": command,
                            "purpose": "Check the task-relevant next hop and interface."})

    def respond(request):
        try:
            body = json.loads(request.content)
            wire.append(body)
            n = len(wire)
            if n == 1:
                return runtime.tools_reply(*read(CORE, RIB), read(CORE, ADDRESS_TABLE))
            if n == 2:
                return runtime.tools_reply(*query)
            feedback = tuple(
                row for msg in body["messages"] if msg["role"] == "tool"
                if (row := json.loads(msg["content"]).get("evidence_access_feedback", {})).get("mode")
                == "FIND_ADDRESS"
            )
            assert len(feedback) == 1, n
            if n == 3:
                [association] = [row for row in feedback[0]["reference_associations"]
                                 if row["reference"]["prefix"] == "0.0.0.0/0"]
                assert association["match_status"] == "NO_VISIBLE_MATCH"
                sent_association.append(association)
                return runtime.tools_reply(*read(FW, ADDRESS_TABLE))
            assert n == 4
            assert feedback[0]["delivery_context"] == "HISTORICAL_REQUEST"
            report = sent_association[0]["report_ref"]
            assert report in feedback[0]["historical_no_visible_match_for"]
            assert "reference_associations" not in feedback[0]
            topology = user_payload(body)["context_pack"]["topology"]
            [candidate] = [row for row in topology["reference_associations"] if row["report_ref"] == report]
            assert candidate["match_status"] == "ONE_ADDRESS_MATCH"
            assert candidate["resolution"] == "UNRESOLVED"
            [match] = candidate["matches"]
            assert match["endpoint"]["identity"] == port
            assert match["scope_status"] == "UNKNOWN"
            refs = {row["id"]: row for row in topology["nodes"]}
            [device] = [row for row in topology["device_connections"] if row["device"] == FW]
            assert match["endpoint_ref"] in device["interface_refs"]
            assert refs[match["endpoint_ref"]]["object"]["identity"] == port
            assert report in device["candidate_for"]
            assert report not in device.get("relation_refs", ())
            assert len(topology["device_connections"]) <= 4
            assert not any(row["relation_type"] == "PHYSICAL_LINK" for row in topology["edges"])
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "PARTIAL",
                "unresolved_premises": [{
                    "premise": "Next hop ownership is unconfirmed.",
                    "impact_on_diagnosis": "Address equality does not establish adjacency.",
                }],
            })
        except Exception as exc:
            failures.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False),
    ))
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    args = Namespace(model="deepseek-flash", scoping_research=False, scoping_wide_topology=True)
    result = await _diagnose(
        args, CTBenchCase.load(CORPUS / "q37_full_question_information.json"), store,
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment.from_captures(replay, 37, root), "case:association-continuity:",
        scoping_only=True, scoping_limits=_initial_scoping_limits(args),
    )
    if failures:
        raise failures[0]
    assert len(wire) == 4 and replay.reads == reads
    assert not runtime.events(result, "scoping_interaction_stopped")
    with store.transaction(write=False) as tx:
        [scoping] = tx.scoping_results(result.case_id)
        assert scoping.local_payload is not None and scoping.communication_ref is None
        assert scoping.local_payload.handoff_readiness == "PARTIAL"
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
        assert ledger.used[BudgetResource.NETWORK_READ] == 3
        assert ledger.used[BudgetResource.LLM_CALL] == 4
        assert not any(row.relation_type == "REFERENCE_BINDING" for row in tx.topology(result.case_id).edges.values())
