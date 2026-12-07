"""P0-B acceptance on final requests from the production Host and OpenAI SDK."""

import json

import pytest
import test_runtime_p01 as runtime

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.context import TopologyPool


@pytest.mark.parametrize("material", ["interface_facts", "vrrp_relationships"])
async def test_selected_semantics_stable_across_case_ids_and_storage_order(tmp_path, monkeypatch, material):
    if material == "interface_facts":
        command = "display ip interface brief"
        stdout = "Interface IP Address/Mask Physical Protocol VPN\n" + "".join(
            f"Vlanif{i} 192.0.2.{i}/24 up up --\n" for i in range(1, 41)
        )
    else:
        command = "display vrrp verbose"
        stdout = "".join(
            f"Vlanif{i} | Virtual Router {i}\n Virtual IP : 192.0.2.{i}\n State : Master\n"
            for i in range(1, 41)
        )

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {"status": "success", "question_id": 1, "devices": ["CE"], "device_count": 1}
            else:
                assert payload["command"] == command
                body = {"status": "success", "device_name": "CE", "command_executed": command,
                        "result": stdout}
            return HTTPReply(200, json.dumps(body).encode())

    initial_active = InMemoryEvidenceLedger.active_for_case
    initial_ingest = TopologyPool.ingest
    results = []
    ids = []
    for index in range(3):
        root = tmp_path / str(index)
        root.mkdir()
        bodies = {}

        def order(items):
            if index == 1:
                return items[::-1]
            return (*items[1::2], *items[::2]) if index == 2 else items

        def active(ledger, case_id):
            return tuple(order(initial_active(ledger, case_id)))

        def ingest(pool, relations, *, attributes=(), locate=None):
            return initial_ingest(
                pool, order(tuple(relations)), attributes=order(tuple(attributes)), locate=locate,
            )

        def provider(request):
            wire = json.loads(request.content)
            messages = wire["messages"]
            if "tools" not in wire:
                return runtime.completion(content=runtime.SCOPING)
            role = messages[0]["content"]
            payload = json.loads(messages[-1]["content"])
            pack = payload["context_pack"]
            assert "decision_input" not in payload
            if role.startswith("# Scoping Agent"):
                assert "epistemic_state" not in pack
                if not pack.get("observation_summary"):
                    return runtime.tools_reply("read_cli", {
                        "device": "CE", "command": command, "purpose": "Observe local interfaces.",
                    })
                bodies["scoping"] = request.content
                return runtime.tools_reply("return_result", {
                    "summary": "Observed local interfaces.", "unresolved": ["Forwarding state."],
                })
            assert role.startswith("# General Diagnosis Agent")
            bodies["gda"] = request.content
            return runtime.tools_reply("abstain", {"reason": "Forwarding state remains unresolved."})

        case_id = f"case:p0b-pair-{index}"
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
                Replay(), 1, {"CE": (command,)},
            ))
            patch.setattr(InMemoryEvidenceLedger, "active_for_case", active)
            patch.setattr(TopologyPool, "ingest", ingest)
            result, store = await runtime.run_case(
                root, patch, provider, case_id=case_id, operations={READ_CLI},
                scoping_limits=ScopingLimits(max_calls=3, case_reserve=()),
            )
        assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
        for name, body in bodies.items():
            (root / f"{name}-request.json").write_bytes(body)
        pack = json.loads(json.loads(bodies["gda"])["messages"][-1]["content"])["context_pack"]
        scoping = json.loads(json.loads(bodies["scoping"])["messages"][-1]["content"])["context_pack"]
        with store.transaction(write=False) as tx:
            evidence = {item.evidence_id: item for item in tx.evidence(case_id)}
            topology = tx.topology(case_id)
            observations = tx.observations(case_id)
        assert len(observations) == 1
        if material == "interface_facts":
            assert len(evidence) == 41 and len(pack["evidence_catalog"]) == 24
            assert not pack["evidence_summary"] and all("fact" not in row for row in pack["evidence_catalog"])
        else:
            assert len(topology.edges) == 40
            assert 0 < len(pack["topology"]["edges"]) < len(topology.edges)
        assert all(row["command"] == command for view in (pack, scoping) for row in view["observation_summary"])
        assert scoping["evidence_summary"] and all(row["fact"] for row in scoping["evidence_summary"])
        assert 0 < len(pack["scoping_result"]["topology_refs"]) < len(topology.nodes)
        assert 0 < len(pack["topology"]["nodes"]) < len(topology.nodes)
        ids.append(tuple(row["id"] for row in pack["topology"]["nodes"]))
        results.append({
            "handoff": tuple(topology.semantic_key(ref) for ref in pack["scoping_result"]["topology_refs"]),
            "gda_nodes": tuple(row["object"] for row in pack["topology"]["nodes"]),
            "gda_edges": tuple(topology.semantic_key(row["id"]) for row in pack["topology"].get("edges", ())),
            "gda_locators": tuple((row["content_kind"], evidence[row["evidence_id"]].fact.get("object"))
                                  for row in pack.get("evidence_catalog", ())),
            "gda_facts": tuple(row["fact"] for row in pack["evidence_summary"]),
            "scoping_facts": tuple(row["fact"] for row in scoping["evidence_summary"]),
        })

    assert len(set(ids)) == 3
    assert results[0] == results[1] == results[2]
