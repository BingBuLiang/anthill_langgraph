"""Integration tests for SDO-P2 Skill-driven Knowledge Acquisition & Epistemic Isolation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

import pytest
from gda_fixtures import validate_scripted_turn
from pydantic import BaseModel

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.diagnosis import CliReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.evidence_access import (
    EvidenceAction,
    ReadEvidenceAction,
)
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisTurn,
    Hypothesis,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
)
from anthill.knowledge.skills import SkillRegistry, SkillSessionState
from anthill.network.capabilities import READ_BGP_ROUTE, READ_DEVICE_CONFIG
from anthill.network.environment import LabEnvironment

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


class _SkillDrivenScriptedModel(StructuredModel):
    def __init__(self) -> None:
        self.general_calls: list[dict] = []

    async def propose(
        self,
        role: str,
        instructions: str,
        payload: object,
        schema: type[TModel],
    ) -> TModel:
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload, {
                "goal": {
                    "symptoms": [
                        {
                            "symptom_id": "sym-1",
                            "description": "OSPF neighbor on CE stuck in ExStart.",
                        }
                    ]
                },
            })
        assert role == "diagnosis.general"
        assert isinstance(payload, dict)
        self.general_calls.append(payload)
        pack = payload["context_pack"]
        step = len(self.general_calls)

        if step == 1:
            assert not pack.get("knowledge_slices")
            assert any(
                e["skill_id"] == "diagnostic.ospf" and not e.get("loaded_sections")
                for e in pack["skill_catalog"]
            )
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=LoadSkillDiagnosisAction(
                    request=SkillLoadProposal(
                        skill_id="diagnostic.ospf",
                        purpose="Understand OSPF before investigating",
                    ),
                ),
            )
        elif step == 2:
            assert pack["skill_feedback"]["status"] == "LOADED"
            assert [(row["skill_id"], row["section_id"]) for row in pack["knowledge_slices"]] == [
                ("diagnostic.ospf", "SKILL"),
            ]
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=LoadSkillDiagnosisAction(
                    request=SkillLoadProposal(
                        skill_id="diagnostic.ospf",
                        section="adjacency",
                        purpose="Understand OSPF adjacency states before reading device",
                    ),
                ),
            )
        elif step == 3:
            assert any(
                s["skill_id"] == "diagnostic.ospf" and s["section_id"] == "adjacency"
                for s in pack["knowledge_slices"]
            )
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=LoadSkillDiagnosisAction(
                    request=SkillLoadProposal(
                        skill_id="vendor.frr",
                        section="ospf",
                        purpose="Check FRR OSPF neighbor command syntax and JSON fields",
                    ),
                ),
            )
        elif step == 4:
            # Stage K3 reference must now be in actual model input
            assert any(
                s["skill_id"] == "vendor.frr" and s["section_id"] == "ospf"
                for s in pack["knowledge_slices"]
            )
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=ReadCliDiagnosisAction(
                    request=CliReadProposal(
                        device="CE",
                        command="show ip ospf neighbor json",
                        purpose="Observe OSPF neighbor state on CE",
                    ),
                ),
            )
        elif step == 5:
            obs_id = pack["read_feedback"]["observation_id"]
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=InspectEvidenceDiagnosisAction(
                    request=EvidenceAction(
                        ReadEvidenceAction(
                            operation="read",
                            observation_ids=(obs_id,),
                            stream="stdout",
                            line=1,
                        )
                    ),
                ),
            )
        elif step == 6:
            window = payload["evidence_working_set"][-1]
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=InspectEvidenceDiagnosisAction(
                    request=EvidenceAction(
                        ReadEvidenceAction(
                            operation="read", observation_ids=(window["observation_id"],),
                            stream="stdout", byte_range=(window["start_byte"], window["end_byte"]),
                        )
                    ),
                ),
            )
        elif step == 7:
            # Adversarial isolation check: Skill ID cannot be cited as evidence_refs
            turn = DiagnosisTurn(
                hypotheses=(
                    Hypothesis(
                        ref="h_bad_ev",
                        mechanism="Testing epistemic isolation",
                        assessment="PROPOSED",
                        rationale="Attempt to cite skill_id as evidence_ref",
                        evidence_refs=("diagnostic.ospf",),
                        fault_targets=("CE",),
                    ),
                ),
                critical_unknowns=(),
                action=AbstainAction(reason="Should be rejected by Host admission"),
            )
        else:
            # After Host rejects invalid evidence_ref, submit valid span_ref and abstain honestly
            evidence = [row["evidence_id"] for row in pack["evidence_summary"]]
            turn = DiagnosisTurn(
                hypotheses=(
                    Hypothesis(
                        ref="h_ospf_exstart",
                        mechanism=(
                            "OSPF neighbor 10.0.0.2 on CE eth0 is stuck in ExStart "
                            "(possible MTU mismatch)"
                        ),
                        assessment="PROPOSED",
                        rationale=(
                            "Observed ExStart/- in raw CLI output; no deterministic OSPF Checker"
                        ),
                        evidence_refs=tuple(evidence),
                        fault_targets=("CE",),
                    ),
                ),
                critical_unknowns=(),
                action=AbstainAction(
                    reason=(
                        "No deterministic OSPF Checker is installed; "
                        "retaining candidate hypothesis."
                    ),
                ),
            )
        data = turn.model_dump(include={"hypotheses", "critical_unknowns", "action", "question_dispositions"})
        if turn.hypotheses:
            hypothesis = turn.hypotheses[0]
            basis = hypothesis.evidence_refs or hypothesis.span_refs
            data["hypotheses"] = [{
                "ref": hypothesis.ref, "mechanism": hypothesis.mechanism,
                "rationale": hypothesis.rationale, "fault_targets": hypothesis.fault_targets,
                "supports": [{"meaning": "Observation", "basis_ids": basis}],
            }]
        return validate_scripted_turn(schema, payload, data)


@pytest.mark.asyncio
async def test_skill_driven_ospf_vertical_slice_and_epistemic_isolation(tmp_path: Path) -> None:
    docker_cli = _fake_frr_docker(tmp_path)
    store = SQLiteDomainStore(tmp_path / "case.db")
    model = _SkillDrivenScriptedModel()
    app = VerificationCaseApplication(
        environment=LabEnvironment(
            lab_name=LAB,
            docker_endpoint=ENDPOINT,
            engine_id="eng-p2",
            docker_cli=str(docker_cli),
        ),
        domain_store=store,
        host_policy=HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}),
            allowed_operations=frozenset({READ_CLI, READ_BGP_ROUTE, READ_DEVICE_CONFIG}),
        ),
        allow_model_raw_output=True,
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _trace: model,
        quotas={
            BudgetResource.NETWORK_READ: 4,
            BudgetResource.ARCHIVE_SCAN_BYTES: 10000,
            BudgetResource.MODEL_RAW_BYTES: 10000,
        },
    )
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case-sdo-p2",
            scenario_id="sdo-p2-ospf",
            question="OSPF neighbor on CE stuck in ExStart.",
            requested_read_devices=("CE", "ISP"),
        ),
    )

    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert result.diagnosis_result is None
    with store.transaction(write=False) as tx:
        observations = tx.observations("case-sdo-p2")
        evidence = tx.evidence("case-sdo-p2")
        spans = tx.spans("case-sdo-p2")

    assert len(observations) == 1
    assert observations[0].operation == READ_CLI
    assert len(evidence) == 1
    assert evidence[0].fact["kind"] == "raw_cli"
    assert not spans
    # Verify Host rejected the attempt to cite skill_id as evidence_ref in step 6
    assert any(
        ev["kind"] == "diagnosis_turn_rejected"
        and "INVALID_HYPOTHESIS_BASIS" in str(ev["payload"])
        for ev in result.diagnosis_trace
    )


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
