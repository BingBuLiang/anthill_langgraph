"""End-to-end SDO-P3 OSPF MTU-mismatch vertical slice & adversarial isolation tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from anthill.contracts.enums import CaseStatus

TModel = TypeVar("TModel", bound=BaseModel)

LAB = "sdo-p3-ospf"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "f" * 64

NEIGH_OUT = json.dumps(
    {"neighbors": {"10.0.0.2": [{"nbrState": "ExStart/-", "ifaceName": "eth0"}]}}
)
CE_IF_OUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "mtu": 1500, "area": "0.0.0.0"}}}
)
ISP_IF_OUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "mtu": 1400, "area": "0.0.0.0"}}}
)


def _fake_ospf_mtu_docker(tmp_path: Path) -> Path:
    script = tmp_path / "fake_docker_p3.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"NEIGH = {NEIGH_OUT!r}\n"
        f"CE_IF = {CE_IF_OUT!r}\n"
        f"ISP_IF = {ISP_IF_OUT!r}\n"
        "args = sys.argv[1:]\n"
        "if '--host' in args:\n"
        "    idx = args.index('--host')\n"
        "    args = args[idx+2:]\n"
        "cmd = args[0]\n"
        "if cmd == 'info':\n"
        "    print(json.dumps('eng-p3'))\n"
        "    sys.exit(0)\n"
        "if cmd == 'ps':\n"
        f"    for n in ['ce', 'isp']:\n"
        f"        print(json.dumps([f'clab-{LAB}-' + n, {LAB!r}, n]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'inspect':\n"
        "    cname = args[-1]\n"
        "    node = cname.split('-')[-1]\n"
        f"    print(json.dumps([{CONTAINER_ID!r}, '/' + cname, "
        f"'frrouting/frr:8.4', 'running', {LAB!r}, node]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'exec':\n"
        "    cli = args[-1]\n"
        "    if 'neighbor' in cli:\n"
        "        sys.stdout.write(NEIGH)\n"
        "    elif 'interface' in cli:\n"
        "        # Alternate CE / ISP fixture via call counter file\n"
        f"        marker = {str(tmp_path / 'if_calls.txt')!r}\n"
        "        count = 0\n"
        "        try:\n"
        "            count = int(open(marker).read().strip())\n"
        "        except FileNotFoundError:\n"
        "            pass\n"
        "        open(marker, 'w').write(str(count + 1))\n"
        "        sys.stdout.write(CE_IF if count == 0 else ISP_IF)\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


async def test_shared_ospf_claims_preserve_explicit_relations_and_partial(tmp_path, monkeypatch):
    from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

    step = 0
    refs = {}
    errors = []

    def handle(request):
        nonlocal step
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        pack = payload["context_pack"]
        step += 1
        if step == 1:
            return tools_reply("read_cli", {"request": {
                "device": "CE", "command": "show ip ospf interface json",
                "purpose": "Inspect the configured local interface.",
            }})
        if step == 2:
            [row] = pack["observation_summary"]
            return tools_reply("inspect_evidence", {"request": {
                "operation": "read", "stream": "stdout",
                "observation_ids": [row["observation_id"]], "line": 1,
            }})
        if step == 3:
            [window] = payload["evidence_working_set"]
            refs["material"] = "receipt:" + window["receipt_id"]
            return tools_reply("propose_hypotheses", {"hypotheses": [
                {"mechanism": "An interface parameter mismatch prevents the adjacency.", "rationale": "Compare parameters."},
                {"mechanism": "A peer constraint prevents the adjacency.", "rationale": "Investigate the peer."},
            ]})
        if step == 4:
            refs["hypothesis"] = next(row["ref"] for row in pack["epistemic_state"]["hypotheses"]
                                      if row["mechanism"].startswith("An interface"))
            return tools_reply("submit_claims", {
                "claims": [{"ref": "local:interface", "statement": "The local interface appears in the capture.",
                            "status": "SUPPORTED", "rationale": "The interface is listed.",
                            "basis_refs": [refs["material"]]}],
            })
        graph = pack["cognition_graph"]
        [claim] = [node for node in graph["nodes"] if node["kind"] == "claim"]
        if step == 5:
            return tools_reply("relate", {"relations": [{
                "source_ref": claim["ref"], "target_ref": refs["hypothesis"], "relation": "GROUNDS",
                "reason": "The capture identifies a local comparison target.",
            }]})
        assert any(row["source"]["ref"] == claim["ref"] and row["target"]["ref"] == refs["hypothesis"]
                   for row in graph["relations"])
        return tools_reply("abstain", {
            "reason": "The peer setting has not been observed.",
            "unresolved": ["Compare the peer interface with the local interface."],
        })

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.ABSTAINED
    assert len(result.partial_diagnosis["candidate_hypotheses"]) == 2
    assert result.diagnosis_result is None
    assert result.partial_diagnosis["unresolved"] == ["Compare the peer interface with the local interface."]
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        assert any(event["kind"] == "cognition_committed" and event["payload"]["relations"]
                   for event in tx.diagnosis_events(result.case_id))
    assert events(result, "evidence_window_delivered")
