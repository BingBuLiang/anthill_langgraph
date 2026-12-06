"""End-to-end SDO-P3 OSPF MTU-mismatch vertical slice & adversarial isolation tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

import pytest
from gda_fixtures import validate_scripted_turn
from native_tool_fixture import ScriptedVerificationFixture
from pydantic import BaseModel

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.diagnosis import CandidateInterpretation, CliReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.evidence_access import (
    EvidenceAction,
    ReadEvidenceAction,
)
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    CriticalUnknown,
    DiagnosisTurn,
    Hypothesis,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
)
from anthill.network.capabilities import READ_BGP_ROUTE, READ_DEVICE_CONFIG
from anthill.network.environment import LabEnvironment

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


class _P3OspfScriptedModel(ScriptedVerificationFixture, StructuredModel):
    def __init__(self) -> None:
        self.step = 0
        self.requested_handoff = False

    async def propose(
        self,
        role: str,
        instructions: str,
        payload: object,
        schema: type[TModel],
    ) -> TModel:
        if role == "diagnosis.verifier":
            return schema.model_validate({"action": {
                "kind": "STOP", "reason": "The adjacency output warrants reading interface parameters on both devices.",
            }})
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload, {
                "seed_hints": ["CE", "ISP"],
                "goal": {
                    "symptoms": [
                        {
                            "symptom_id": "sym-1",
                            "description": "OSPF adjacency between CE and ISP stuck in ExStart.",
                            "object_hints": ["CE", "ISP"],
                        }
                    ]
                },
            })
        assert role == "diagnosis.general"
        assert isinstance(payload, dict)
        pack = payload["context_pack"]
        self.step += 1
        s = self.step

        if s == 1:
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=LoadSkillDiagnosisAction(
                    request=SkillLoadProposal(
                        skill_id="diagnostic.ospf",
                        purpose="Check OSPF ExStart diagnostic leads",
                    ),
                ),
            )
        elif s == 2:
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=LoadSkillDiagnosisAction(
                    request=SkillLoadProposal(
                        skill_id="vendor.frr",
                        section="ospf",
                        purpose="Check FRR OSPF commands",
                    ),
                ),
            )
        elif s == 3:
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
        elif s == 4:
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
        elif s == 5:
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
        elif s == 6:
            if self.requested_handoff:
                return schema.model_validate({"action": {"kind": "READ_CLI", "request": {
                    "device": "CE", "command": "show ip ospf interface json",
                    "purpose": "Inspect CE OSPF interface MTU after the independent handoff.",
                }}})
            # Read CE OSPF interface
            span_ce_neigh = next(
                row["evidence_id"] for row in pack["evidence_summary"]
                if row["observation_id"] == payload["evidence_working_set"][0]["observation_id"]
            )
            turn = DiagnosisTurn(
                hypotheses=(
                    Hypothesis(
                        ref="h_mtu_mismatch",
                        mechanism="OSPF ExStart stall may be caused by MTU mismatch",
                        assessment="PROPOSED",
                        rationale="CE neighbor is in ExStart",
                        evidence_refs=(span_ce_neigh,),
                        knowledge_refs=("diagnostic.ospf",),
                        alternative_to=("h_auth_or_area",),
                        fault_targets=("CE",),
                    ),
                    Hypothesis(
                        ref="h_auth_or_area",
                        mechanism="OSPF ExStart/adjacency stall may involve area or auth mismatch",
                        assessment="PROPOSED",
                        rationale="Competing OSPF ExStart hypothesis",
                        knowledge_refs=("diagnostic.ospf",),
                        alternative_to=("h_mtu_mismatch",),
                        fault_targets=("CE", "ISP"),
                    ),
                ),
                candidate_interpretations=(
                    CandidateInterpretation(
                        ref="interp_ce_exstart",
                        kind="DIRECT_READING",
                        claim_text="CE eth0 neighbor 10.0.0.2 is in ExStart/-",
                        target_objects=("CE:eth0",),
                        evidence_refs=(span_ce_neigh,),
                        knowledge_refs=("vendor.frr:ospf",),
                        hypothesis_refs=("h_mtu_mismatch",),
                        relation_to_hypothesis="INDICATES",
                    ),
                ),
                critical_unknowns=(
                    CriticalUnknown(
                        ref="cu_ospf_mtu",
                        question="Do CE and ISP eth0 have matching MTU and no mtu-ignore?",
                        hypothesis_refs=("h_mtu_mismatch", "h_auth_or_area"),
                    ),
                ),
                action=ReadCliDiagnosisAction(
                    request=CliReadProposal(
                        device="CE",
                        command="show ip ospf interface json",
                        purpose="Inspect CE OSPF interface MTU",
                    ),
                ),
            )
        elif s == 7:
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
        elif s == 8:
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
        elif s == 9:
            turn = DiagnosisTurn(
                hypotheses=(),
                critical_unknowns=(),
                action=ReadCliDiagnosisAction(
                    request=CliReadProposal(
                        device="ISP",
                        command="show ip ospf interface json",
                        purpose="Inspect ISP OSPF interface MTU",
                    ),
                ),
            )
        elif s == 10:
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
        elif s == 11:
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
        elif s == 12:
            # Adversarial test: cyclic interpretation dependency must be rejected
            turn = DiagnosisTurn(
                hypotheses=(),
                candidate_interpretations=(
                    CandidateInterpretation(
                        ref="interp_cycle_a",
                        kind="COMBINATION_INFERENCE",
                        claim_text="Cycle A",
                        depends_on_interpretations=("interp_cycle_b",),
                    ),
                    CandidateInterpretation(
                        ref="interp_cycle_b",
                        kind="COMBINATION_INFERENCE",
                        claim_text="Cycle B",
                        depends_on_interpretations=("interp_cycle_a",),
                    ),
                ),
                critical_unknowns=(),
                action=AbstainAction(reason="Should be rejected due to cycle"),
            )
        elif s == 13:
            # Adversarial test: forged knowledge_refs must be rejected
            turn = DiagnosisTurn(
                hypotheses=(),
                candidate_interpretations=(
                    CandidateInterpretation(
                        ref="interp_bad_k",
                        kind="DIRECT_READING",
                        claim_text="Forged knowledge ref",
                        knowledge_refs=("nonexistent.skill",),
                    ),
                ),
                critical_unknowns=(),
                action=AbstainAction(reason="Should be rejected due to invalid knowledge_ref"),
            )
        else:
            raw = [row["evidence_id"] for row in pack["evidence_summary"]
                   if row["fact"].get("kind") == "raw_cli"]
            _, span_ce_if, span_isp_if = raw
            turn = DiagnosisTurn(
                hypotheses=(
                    Hypothesis(
                        ref="h_mtu_mismatch",
                        mechanism="OSPF ExStart stall between CE (MTU 1500) and ISP (MTU 1400)",
                        assessment="PROPOSED",
                        rationale="Combined raw CLI readings indicate MTU mismatch",
                        evidence_refs=(span_ce_if, span_isp_if),
                        knowledge_refs=("diagnostic.ospf", "vendor.frr:ospf"),
                        interpretation_refs=("interp_mtu_mismatch",),
                        alternative_to=("h_auth_or_area",),
                        fault_targets=("CE", "ISP"),
                    ),
                ),
                candidate_interpretations=(
                    CandidateInterpretation(
                        ref="interp_mtu_mismatch",
                        kind="COMBINATION_INFERENCE",
                        claim_text="CE eth0 MTU 1500 differs from ISP eth0 MTU 1400",
                        target_objects=("CE:eth0", "ISP:eth0"),
                        evidence_refs=(span_ce_if, span_isp_if),
                        depends_on_interpretations=("interp_ce_exstart",),
                        knowledge_refs=("diagnostic.ospf",),
                        hypothesis_refs=("h_mtu_mismatch",),
                        relation_to_hypothesis="INDICATES",
                        unresolved_preconditions=("No deterministic OSPF Checker available",),
                    ),
                ),
                critical_unknowns=(),
                action=AbstainAction(
                    reason=(
                        "Candidate MTU mismatch identified from raw EvidenceSpans; "
                        "no deterministic OSPF Checker is installed, abstaining honestly."
                    ),
                ),
            )
        data = {key: value for key, value in turn.model_dump(mode="json").items()
                if key in schema.model_fields}
        if s == 6:
            self.requested_handoff = True
            self.step -= 1
            data["action"] = {
                "kind": "VERIFY_OPEN",
                "goal": {
                    "mode": "premise",
                    "question": "What does the existing CE OSPF adjacency output establish?",
                    "related_hypotheses": ["h_mtu_mismatch", "h_auth_or_area"],
                },
                "targets": [{"device": "CE"}],
            }
        for hypothesis in data["hypotheses"]:
            hypothesis.pop("span_refs", None)
            for field in ("knowledge_refs", "interpretation_refs", "alternative_to", "finding_refs"):
                hypothesis.pop(field, None)
            allowed = schema.model_json_schema()["$defs"]["HypothesisUpdate"]["properties"]
            for field in tuple(hypothesis):
                if field not in allowed:
                    hypothesis.pop(field)
        return validate_scripted_turn(schema, payload, data)


@pytest.mark.asyncio
async def test_p3_ospf_mtu_vertical_slice_and_candidate_rca(tmp_path: Path) -> None:
    docker_cli = _fake_ospf_mtu_docker(tmp_path)
    store = SQLiteDomainStore(tmp_path / "case_p3.db")
    model = _P3OspfScriptedModel()
    app = VerificationCaseApplication(
        environment=LabEnvironment(
            lab_name=LAB,
            docker_endpoint=ENDPOINT,
            engine_id="eng-p3",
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
            BudgetResource.NETWORK_READ: 6,
            BudgetResource.ARCHIVE_SCAN_BYTES: 50_000,
            BudgetResource.MODEL_RAW_BYTES: 50_000,
        },
    )
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case-p3-ospf",
            scenario_id="sdo-p3-ospf",
            question="OSPF adjacency between CE and ISP is stuck in ExStart.",
            requested_read_devices=("CE", "ISP"),
        ),
    )

    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-3:]
    assert result.diagnosis_result is None
    assert result.partial_diagnosis is not None
    partial = result.partial_diagnosis

    # No deterministic OSPF Checker -> verified_claims MUST be empty
    assert partial["verified_claims"] == []
    assert "certainty_disclaimer" in partial

    # Competing hypotheses & candidate interpretations preserved with real EvidenceSpans
    assert set(partial["candidate_hypotheses"]) == {"h_mtu_mismatch", "h_auth_or_area"}
    interps = partial["candidate_interpretations"]
    assert isinstance(interps, list) and len(interps) == 2
    assert {i["ref"] for i in interps} == {"interp_ce_exstart", "interp_mtu_mismatch"}
    assert len({row["payload"]["observation_id"] for row in result.diagnosis_trace
                if row["kind"] == "evidence_window_delivered"}) == 3
    assert len(partial["used_knowledge"]) == 2

    graph_sum = partial["explanation_graph_summary"]
    assert graph_sum["source_observation_count"] == 3
    assert graph_sum["nodes"] >= 9
    assert graph_sum["edges"] >= 8

    # Adversarial rejections verified in trace
    rejected_reasons = [
        str(ev["payload"].get("reason", ""))
        for ev in result.diagnosis_trace
        if ev["kind"] == "diagnosis_turn_rejected"
    ]
    assert any("CYCLIC_INTERPRETATION_DEPENDENCY" in r for r in rejected_reasons)
    assert any("INVALID_KNOWLEDGE_REFERENCE" in r for r in rejected_reasons)
