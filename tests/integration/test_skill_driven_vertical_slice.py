"""Integration tests for SDO-P2 Skill-driven Knowledge Acquisition & Epistemic Isolation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from anthill.contracts.enums import CaseStatus
from anthill.knowledge.skills import SkillRegistry, SkillSessionState

TModel = TypeVar("TModel", bound=BaseModel)

LAB = "sdo-p2-e2e"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "e" * 64
OSPF_EXSTART_OUTPUT = json.dumps(
    {"neighbors": {"10.0.0.2": [{"nbrState": "ExStart/-", "ifaceName": "eth0"}]}}
)


def _fake_frr_docker(tmp_path: Path) -> Path:
    script = tmp_path / "fake_docker_p2.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"OUT = {OSPF_EXSTART_OUTPUT!r}\n"
        "args = sys.argv[1:]\n"
        "if '--host' in args:\n"
        "    idx = args.index('--host')\n"
        "    args = args[idx+2:]\n"
        "cmd = args[0]\n"
        "if cmd == 'info':\n"
        "    print(json.dumps('eng-p2'))\n"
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
        "    sys.stdout.write(OUT)\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


async def test_skill_driven_ospf_vertical_slice_and_epistemic_isolation(tmp_path, monkeypatch):
    from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

    general = 0
    errors = []

    def handle(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        general += 1
        if general == 1:
            return tools_reply("load_skill", {"query": "OSPF"})
        if general == 2:
            return tools_reply("load_skill", {"skill_id": "diagnostic.ospf"})
        if general == 3:
            [entry] = [row for row in payload["context_pack"]["skill_catalog"]
                       if row["skill_id"] == "diagnostic.ospf"]
            [section] = entry["loaded_sections"]
            assert payload["context_pack"]["skill_feedback"]["status"] == "LOADED"
            return tools_reply("load_skill", {"skill_id": entry["skill_id"], "section": section})
        if general == 4:
            assert payload["context_pack"]["skill_feedback"]["status"] == "REUSED"
            return tools_reply("read_cli", {"request": {
                "device": "CE", "command": "show ip ospf neighbor json",
                "purpose": "Observe the neighbor state suggested by investigation guidance.",
            }})
        if general == 5:
            return tools_reply("submit_claims", {"claims": [{
                "ref": "local:neighbor", "statement": "The local neighbor is in ExStart.",
                "status": "SUPPORTED", "rationale": "Try treating reference material as field evidence.",
                "basis_refs": ["skill:protocol.ospf"],
            }]})
        assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_FOUND"
        return tools_reply("abstain", {"reason": "A skill describes mechanisms but cannot establish current state."})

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
    assert result.diagnostic_decision == "abstain"
    assert events(result, "skill_discovered")
    assert not events(result, "cognition_committed")
    with store.transaction(write=False) as tx:
        loads = [row["payload"] for row in tx.diagnosis_events(result.case_id)
                 if row["kind"] == "skill_loaded"]
        assert [(row["section_id"], row["status"]) for row in loads] == [
            ("SKILL", "LOADED"), ("SKILL", "REUSED"),
        ]
        assert loads[0]["skill_load_calls"] == loads[1]["skill_load_calls"] == 1
        [observation] = tx.observations(result.case_id)
        assert observation.operation == "READ_CLI"
        [evidence] = tx.evidence(result.case_id)
        assert evidence.observation_id == observation.observation_id and evidence.fact["kind"] == "raw_cli"


def test_declarative_skill_extension_cost_without_core_code_changes(tmp_path: Path) -> None:
    # Add a brand-new declarative Skill without touching Python core, Schemas, Parsers, or Checkers
    skill_dir = tmp_path / "vendors" / "frr_extra"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "skill_id: vendor.frr.isis_preview\n"
        "version: 1.0.0\n"
        "kind: vendor\n"
        "summary: Experimental IS-IS CLI guide.\n"
        "applicability:\n"
        "  vendor: frrouting\n"
        "  os_family: frr\n"
        "  os_versions: []\n"
        "topics:\n"
        "  - isis\n"
        "related_capabilities: []\n"
        "references: []\n"
        "---\n\n"
        "Try `show isis neighbor`.\n",
        encoding="utf-8",
    )
    reg = SkillRegistry.from_directory(tmp_path)
    state = SkillSessionState(registry=reg, platforms=frozenset({"frr"}))
    fb = state.load("vendor.frr.isis_preview")
    assert fb.status == "LOADED"
    # Even though the new Skill mentions `show isis neighbor`, CommandSafetyPolicy still denies it
    from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY

    assert (
        DEFAULT_CLI_SAFETY_POLICY.admit(
            platform="frr", command="show isis neighbor"
        ).admitted
        is False
    )
