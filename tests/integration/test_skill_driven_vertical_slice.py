"""Model-side Skill guidance remains distinct from actually observed configuration and state."""

import json
from pathlib import Path

from test_runtime_evaluation import CASE, diagnose, feedback_from_wire

from anthill.case.records import CaseStatus
from anthill.host.policy import HostPolicy
from anthill.host.resources import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.knowledge.skills import SkillRegistry
from anthill.network.environment import LabEnvironment
from anthill.network.reads import READ_CLI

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
    turn = 0
    submitted = []
    saved = {}
    store = SQLiteDomainStore(tmp_path / "case.db")
    environment = LabEnvironment(
        lab_name=LAB,
        docker_endpoint=ENDPOINT,
        engine_id="eng-p2",
        docker_cli=str(_fake_frr_docker(tmp_path)),
    )

    def respond(ctx):
        nonlocal turn
        turn += 1
        feedback = feedback_from_wire(ctx, submitted[-1])
        if turn == 1:
            return [("load_skill", {"query": "OSPF"})]
        if turn == 2:
            [search] = feedback
            assert search["result"]["status"] == "CATALOG_SEARCHED"
            return [("load_skill", {"skill_id": "diagnostic.ospf"})]
        if turn == 3:
            [load] = feedback
            assert load["result"]["status"] == "LOADED"
            loaded = load["result"]
            saved["skill"] = loaded["source_ref"]
            return [
                (
                    "load_skill",
                    {
                        "skill_id": loaded["skill_id"],
                        "section": loaded["section_id"],
                    },
                )
            ]
        if turn == 4:
            assert feedback[0]["result"]["status"] == "ALREADY_VISIBLE"
            return [
                (
                    "read_cli",
                    {
                        "device": "CE",
                        "command": "show ip ospf neighbor json",
                        "purpose": "Observe the neighbor state suggested by the guide.",
                    },
                )
            ]
        if turn == 5:
            assert feedback[0]["result"]["physical_reads"] == 1
            assert saved["skill"] not in ctx["workbench"]["material_refs"]
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "An adjacency failure may explain the symptoms.",
                                "fault_targets": ["CE"],
                                "rationale": "Test the skill-vs-fact boundary.",
                                "basis_refs": [saved["skill"]],
                            }
                        ]
                    },
                )
            ]
        if turn == 6:
            assert feedback[0]["outcome"] == "REJECTED"
            return [
                (
                    "propose_result",
                    {
                        "kind": "ABSTAIN",
                        "reason": "Guidance alone does not establish a cause.",
                    },
                )
            ]
        return [
            ("finish", {"content": "No established cause.", "references": [feedback[0]["result"]]})
        ]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        environment=environment,
        question="An OSPF peer is unreachable from CE.",
        host_policy=HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}), allowed_operations=frozenset({READ_CLI})
        ),
    )
    assert result.status is CaseStatus.ABSTAINED
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        logs = tx.diagnosis_events(CASE)
        assert not any(e["kind"] == "cognition_committed" for e in logs)
        loads = [
            e
            for e in logs
            if e.get("name") == "load_skill" and e.get("result", {}).get("status") == "LOADED"
        ]
        assert [e["result"]["skill_id"] for e in loads] == ["diagnostic.ospf"] * 2
        [observation] = tx.observations(CASE)
        [evidence] = tx.evidence(CASE)
        assert observation.operation == READ_CLI
        assert evidence.observation_id == observation.observation_id
        assert evidence.fact["kind"] == "raw_cli"
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1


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
    fb = reg.load("vendor.frr.isis_preview", platforms={"frr"})
    assert fb.status == "LOADED"
    # Even though the new Skill mentions `show isis neighbor`, CommandSafetyPolicy still denies it
    from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY

    assert (
        DEFAULT_CLI_SAFETY_POLICY.admit(platform="frr", command="show isis neighbor").admitted
        is False
    )
