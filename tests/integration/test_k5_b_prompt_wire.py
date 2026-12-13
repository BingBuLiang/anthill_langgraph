"""T7: compare authenticated Retest System text and exercise the real native loop."""

from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace

import httpx
import openai
import pytest
from native_tool_fixture import scoping_handoff

from anthill.case.orchestration.dynamic_scoping import INITIAL_SCOPING_LIMITS
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from gda_fixtures import sdk_feedback
from test_structural_assertions_k4 import (
    CORE, OFFLINE_ORIGIN, Q37, QUOTAS, RIB, ROOT, FrozenCapture, ReplayOnly,
    ScriptedProvider, assert_committed_reads, collect_windows, locus, observe,
    open_relation, receipt, workbench,
)


RETEST = ROOT / ".anthill/ctbench/k5-a-retest-live-20261209"
PROMPT = ROOT / "src/anthill/agents/definitions/scoping.md"
ORIGINAL_PROMPT_SHA = "48013dc95b5c40bfec793839f839f41db0a3357416b9f4d0dd8a0b56a1091509"
ORIGINAL_WIRE_SHA = "a2d751a8ab855e57802d2c07e41a724f7302bcdaf26c2ff9ead32bfabaa4013c"
CLIENT = "EMPLOYEE_WIFI_CLIENT02"
VRRP = "display vrrp verbose"
READS = ((CLIENT, "ip route"), (CLIENT, "ip neigh show dev eth0"), (CORE, VRRP), (CORE, RIB))


def retest_material():
    """Check the archived wire across all three runs and open Run 01 captures read-only."""
    if not (RETEST / "run-01/state.sqlite3").is_file():
        pytest.skip("Authenticated K5-A-Retest SDK/StaticReplay archive is not installed")
    prior = []
    for run in ("run-01", "run-02", "run-03"):
        requests = sorted((RETEST / run / "sdk").glob("*-request.json"))
        assert len(requests) == (7 if run == "run-03" else 8)
        prior.extend(json.loads(path.read_bytes())["body"] for path in requests)
    systems = [wire["messages"][0]["content"].encode() for wire in prior]
    assert {sha256(system).hexdigest() for system in systems} == {ORIGINAL_WIRE_SHA}
    old_prompt, replay_suffix = systems[0][:5219], systems[0][5219:]
    assert sha256(old_prompt).hexdigest() == ORIGINAL_PROMPT_SHA
    location = RETEST / "run-01"
    with sqlite3.connect((location / "state.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        rows = [json.loads(payload) for (payload,) in db.execute("select payload from observations")]
    captures = {}
    for row in rows:
        key = row["device"], row["request"]["args"]["command"]
        if key in READS:
            [stdout] = [stream for stream in row["raw_output_refs"] if stream["stream"] == "stdout"]
            captures[key] = FrozenCapture(
                location, sha256(row["case_id"].encode()).hexdigest(),
                row["payload"]["http_body_sha256"], stdout["digest"], stdout["captured_bytes"],
            ).body()
    assert captures.keys() == set(READS)
    return replay_suffix, captures


async def test_k5_b_prompt_is_wire_exact_and_native_turn_order_remains_free(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_ctbench import _diagnose

    replay_suffix, captures = retest_material()
    after = PROMPT.read_bytes()
    assert after.startswith(b"# Scoping Agent")
    assert b"Read configurations" in after and b"operational state" in after
    assert b"actual forwarding" in after and b"Leave incident-level causation to diagnosis" in after
    assert b"`structure_update`" in after and b"unresolved premises" in after
    assert not any(
        forbidden in after.decode().casefold() for forbidden in (
            "q37", "core_sw", "employee_wifi", "googlewebserver", "10.1.110.254", "vlanif110", "vrid",
            "node_ref", "object_type", "route_hints", "at least one relation", "after every read",
        )
    )

    replay = ReplayOnly(
        question=37, devices=tuple(p.name for p in Q37.iterdir() if p.is_dir()), envelopes=captures,
    )
    environment = CTBenchEnvironment.from_captures(replay, 37, Q37)
    case = CTBenchCase.load(Q37.parent / "q37_full_question_information.json")
    store = SQLiteDomainStore(tmp_path / "k5-b-t7.sqlite3")
    received = {}
    committed_refs = []
    observed_system = set()
    ordered_actions = []

    def reply(role, turn, wire):
        assert role == "scoping"
        assert wire["messages"][0]["role"] == "system"
        system = wire["messages"][0]["content"].encode()
        assert system == after + replay_suffix
        menu = {tool["function"]["name"]: tool["function"] for tool in wire["tools"]}
        assert {"observe", "explore", "structure_update", "handoff"} <= menu.keys()
        assert "handoff_readiness" in menu["handoff"]["parameters"]["properties"]
        observed_system.add(sha256(system).hexdigest())
        collect_windows(wire, received)
        current = sdk_feedback(wire["messages"])
        if turn <= 2:
            # Three consecutive reads, across two exchanges, are perfectly legal.
            # Deliberately do not ask to construct intermediate knowledge from any one read.
            actions = [observe(*key) for key in (READS[:2] if turn == 1 else READS[2:3])]
        elif turn == 3:
            actions = [("explore", {
                "mode": "GET_RELATIONS", "device": CORE, "relation_type": "VRRP_INSTANCE_ON_INTERFACE",
            })]
        elif turn == 4:
            [query] = current.values()
            assert query["evidence_access_feedback"]["status"] == "OK"
            assert query["evidence_access_feedback"]["edges"]
            assert len(replay.calls) == 3
            assert "default via 10.1.110.254 dev eth0" in received[(*READS[0], 0)]["text"]
            assert "00:00:5e:00:01:05" in received[(*READS[1], 0)]["text"]
            assert "Vlanif110 | Virtual Router 5" in received[(*READS[2], 0)]["text"]
            actions = [("structure_update", {"assertions": [open_relation(
                locus(CLIENT, "interface", "eth0"), "default_gateway_is",
                locus(CORE, "interface", "Vlanif110"),
                [receipt(received, *key) for key in READS[:3]],
                "The client default route and neighbor entry match the active CORE gateway VIP and MAC.",
            )]})]
        elif turn == 5:
            [aggregate] = current.values()
            [outcome] = aggregate["results"]
            assert outcome["outcome"] == "WRITTEN" and outcome["basis_indices"] == [0, 1, 2]
            committed_refs.extend(outcome["refs"])
            assert any(ref.startswith("topology:edge:") for ref in committed_refs)
            assert workbench(wire)["remaining_resources"]["NETWORK_READ"] == QUOTAS[BudgetResource.NETWORK_READ] - len(replay.calls)
            actions = [observe(*READS[3])]
        else:
            assert turn == 6
            assert replay.calls == list(READS)
            assert "0.0.0.0/0" in received[(*READS[3], 0)]["text"]
            actions = [("handoff", scoping_handoff(("End-to-end forwarding unverified.", "Forwarding remains unverified.")))]
        ordered_actions.extend(name for name, _ in actions)
        return actions

    provider = ScriptedProvider(reply)
    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: sdk(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    result = await _diagnose(
        SimpleNamespace(model="fixture"), case, store,
        {
            "OPENAI_API_KEY": "offline-only-k5-b-t7",
            "OPENAI_BASE_URL": OFFLINE_ORIGIN,
            "ANTHILL_DEEPSEEK_THINKING": "false",
        },
        environment, "case:ctbench-q37:k5-b-t7-", scoping_only=True,
        scoping_limits=INITIAL_SCOPING_LIMITS, quotas=QUOTAS,
    )
    provider.require_transport_evidence(result)
    assert observed_system == {sha256(after + replay_suffix).hexdigest()} and len(provider.attempts) == 6
    assert ordered_actions == [
        "observe", "observe", "observe", "explore", "structure_update", "observe", "handoff",
    ]
    assert_committed_reads(result, store, replay)
    with store.transaction(write=False) as tx:
        [handoff] = tx.scoping_results(result.case_id)
        assert any(ref in handoff.topology_refs for ref in committed_refs if ref.startswith("topology:edge:"))
        assert handoff.budget_used[BudgetResource.NETWORK_READ] == 4
        assert handoff.budget_used[BudgetResource.LLM_CALL] == 6
