"""Production vertical-slice integration tests for SDO-P4-A.1 (Scenarios A, C, D)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

import pytest
from gda_fixtures import validate_scripted_turn
from pydantic import BaseModel

from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.diagnosis import CliReadProposal
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.evidence_access import (
    EvidenceAction,
    ReadEvidenceAction,
    RetainEvidenceAction,
)
from anthill.contracts.goals import GoalResolutionStatus, VerificationReport
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisTurn,
    Hypothesis,
    InspectEvidenceDiagnosisAction,
    ReadCliDiagnosisAction,
)
from anthill.network.capabilities import READ_BGP_ROUTE
from anthill.network.environment import LabEnvironment

TModel = TypeVar("TModel", bound=BaseModel)

LAB = "p4a1-slice"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "e" * 64

CE_IF_OUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "mtu": 1500, "area": "0.0.0.0"}}}
)
BGP_ROUTE_OUT = json.dumps(
    {
        "vrfId": 0,
        "vrfName": "default",
        "routes": {"10.10.10.0/24": [
            {
                "valid": True,
                "bestpath": True,
                "prefix": "10.10.10.0",
                "prefixLen": 24,
                "network": "10.10.10.0",
                "nexthops": [{"ip": "192.0.2.6"}],
                "peer": {"peerId": "192.0.2.6", "routerId": "192.0.2.6"},
            }
        ]},
    }
)


def _fake_docker(tmp_path: Path) -> Path:
    script = tmp_path / "fake_docker_p4a1.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"CE_IF = {CE_IF_OUT!r}\n"
        f"BGP_ROUTE = {BGP_ROUTE_OUT!r}\n"
        "args = sys.argv[1:]\n"
        "if '--host' in args:\n"
        "    idx = args.index('--host')\n"
        "    args = args[idx+2:]\n"
        "cmd = args[0]\n"
        "if cmd == 'info':\n"
        "    print(json.dumps('eng-p4a1'))\n"
        "    sys.exit(0)\n"
        "if cmd == 'ps':\n"
        f"    for n in ['ce', 'isp']:\n"
        f"        print(json.dumps([f'clab-{LAB}-' + n, {LAB!r}, n]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'inspect':\n"
        "    cname = args[-1]\n"
        "    node = cname.split('-')[-1]\n"
        f"    print(json.dumps([{CONTAINER_ID!r} if node == 'ce' else 'f' * 64, '/' + cname, "
        f"'frrouting/frr:8.4', 'running', {LAB!r}, node]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'exec':\n"
        "    cli = args[-1]\n"
        "    if 'interface' in cli:\n"
        "        sys.stdout.write(CE_IF)\n"
        "    elif '10.10.10.0/24' in cli:\n"
        "        sys.stdout.write(BGP_ROUTE)\n"
        "    else:\n"
        "        sys.stdout.write('{}')\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _app(
    tmp_path: Path,
    model: StructuredModel,
    *,
    quota_overrides: dict[BudgetResource, int] | None = None,
    host_policy: HostPolicy | None = None,
) -> tuple[VerificationCaseApplication, SQLiteDomainStore]:
    docker = _fake_docker(tmp_path)
    store = SQLiteDomainStore(tmp_path / "case.db")
    env = LabEnvironment(
        lab_name=LAB,
        docker_endpoint=ENDPOINT,
        engine_id="eng-p4a1",
        docker_cli=str(docker),
    )
    app = VerificationCaseApplication(
        environment=env,
        domain_store=store,
        host_policy=host_policy or HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}),
            allowed_operations=frozenset({READ_BGP_ROUTE, READ_CLI}),
        ),
        discovery_reads=0,
        allow_model_raw_output=True,
        model_factory=lambda _trace: model,
        quotas={
            BudgetResource.VERIFY_STEP: 4,
            BudgetResource.NETWORK_READ: 6,
            BudgetResource.LLM_CALL: 16,
            BudgetResource.EVIDENCE_ACCESS: 8,
            BudgetResource.ARCHIVE_SCAN_BYTES: 50_000,
            BudgetResource.MODEL_RAW_BYTES: 50_000,
            **(quota_overrides or {}),
        },
    )
    return app, store


# --------------------------------------------------------------------------- #
# Scenario A: Open Goal without registered Predicate
# --------------------------------------------------------------------------- #


class _ScenarioAModel(StructuredModel):
    def __init__(self) -> None:
        self.gda_step = 0
        self.verifier_calls = 0

    async def propose(
        self, role: str, instructions: str, payload: object, schema: type[TModel]
    ) -> TModel:
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "sym-1",
                                "description": "OSPF ExStart between CE and ISP.",
                                "object_hints": ["CE", "ISP"],
                            }
                        ]
                    }
                }
            )
        if role == "diagnosis.general":
            assert isinstance(payload, dict)
            pack = payload["context_pack"]
            self.gda_step += 1
            if self.gda_step == 1:
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(
                            Hypothesis(
                                ref="h-mtu",
                                mechanism="MTU mismatch between CE and ISP",
                                assessment="PROPOSED",
                                rationale="OSPF stuck in ExStart suggests MTU mismatch.",
                                fault_targets=("CE",),
                            ),
                        ),
                        critical_unknowns=(),
                        action=ReadCliDiagnosisAction(
                            request=CliReadProposal(
                                device="CE",
                                command="show ip ospf interface json",
                                purpose="Inspect CE OSPF interface MTU",
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 2:
                obs_id = pack["read_feedback"]["observation_id"]
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(),
                        critical_unknowns=(),
                        action=InspectEvidenceDiagnosisAction(
                            request=EvidenceAction(
                                ReadEvidenceAction(
                                    operation="read",
                                    observation_ids=(obs_id,),
                                    stream="stdout",
                                    line=1,
                                    structure_mode="json_object",
                                )
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 3:
                ev_fb = pack["evidence_access_feedback"]
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(),
                        critical_unknowns=(),
                        action=InspectEvidenceDiagnosisAction(
                            request=EvidenceAction(
                                RetainEvidenceAction(
                                    operation="retain",
                                    receipt_id=ev_fb["windows"][0]["receipt_id"],
                                )
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 4:
                span_id = pack["retained_spans"][0]["span_id"]
                return validate_scripted_turn(schema, payload,
                    {
                        "hypotheses": [],
                        "critical_unknowns": [],
                        "action": {
                            "kind": "VERIFY_OPEN",
                            "question": "判断 CE 与 ISP 的相关接口 MTU 是否存在不一致。",
                            "purpose": "CONFIRM_MECHANISM",
                            "hypothesis_refs": ["h-mtu"],
                            "span_refs": [span_id],
                            "targets": [{"device": "CE"}, {"device": "ISP"}],
                        },
                    }
                )
            return validate_scripted_turn(schema, payload,
                DiagnosisTurn(
                    hypotheses=(),
                    critical_unknowns=(),
                    action=AbstainAction(reason="Open MTU assessment recorded; no formal Checker exists."),
                ).model_dump()
            )
        assert role == "diagnosis.verifier"
        assert isinstance(payload, dict)
        self.verifier_calls += 1
        goal = payload["goal"]
        span_id = goal.span_refs[0]
        if self.verifier_calls == 1:
            return validate_scripted_turn(schema, payload, {"action": {
                "kind": "INSPECT_EVIDENCE",
                "request": {"operation": "selected", "span_id": span_id},
            }})
        return validate_scripted_turn(schema, payload,
            {"action": {
                "kind": "EVALUATE",
                "assessments": [
                    {
                        "statement": "CE eth0 OSPF MTU is 1500.",
                        "premise_role": "FACTUAL",
                        "necessity": "NECESSARY",
                        "assessment": "SUPPORTED",
                        "span_refs": [span_id],
                        "addresses_refs": ["h-mtu"],
                        "explanation": "Observed mtu=1500 in retained span.",
                    }
                ],
            }}
        )


@pytest.mark.asyncio
async def test_scenario_a_open_goal_without_predicate_or_cu_or_operation(
    tmp_path: Path,
) -> None:
    model = _ScenarioAModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case:p4a1-a",
            scenario_id="scen:p4a1-a",
            question="判断 CE 与 ISP 的相关接口 MTU 是否存在不一致。",
            requested_read_devices=("CE", "ISP"),
        )
    )
    assert model.verifier_calls == 5
    assert result.status is CaseStatus.ABSTAINED
    events = [
        e for e in result.diagnosis_trace if e["kind"] == "verification_report"
    ]
    assert len(events) == 1, result.diagnosis_trace[-3:]
    rpt = events[0]["payload"]
    assert rpt["open_assessment_status"] == "ADMITTED"
    assert len(rpt["accepted_assessments"]) == 1
    assert rpt["accepted_assessments"][0]["authority"] == "agent"
    assert rpt["finding_refs"] == []
    assert rpt["current_finding_refs"] == []


# --------------------------------------------------------------------------- #
# Scenario C: Hybrid VerificationTurnProposal (Formal Claim + Open Assessment)
# --------------------------------------------------------------------------- #


class _ScenarioCModel(StructuredModel):
    def __init__(self) -> None:
        self.gda_step = 0
        self.verifier_step = 0

    async def propose(
        self, role: str, instructions: str, payload: object, schema: type[TModel]
    ) -> TModel:
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "sym-1",
                                "description": "Destination 10.10.10.0/24 on CE unreachable.",
                                "object_hints": ["CE"],
                            }
                        ]
                    }
                }
            )
        if role == "diagnosis.general":
            assert isinstance(payload, dict)
            pack = payload["context_pack"]
            self.gda_step += 1
            if self.gda_step == 1:
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(
                            Hypothesis(
                                ref="h-bgp",
                                mechanism="BGP route missing or MTU issue on CE",
                                assessment="PROPOSED",
                                rationale="Need both BGP route check and open assessment.",
                                fault_targets=("CE",),
                            ),
                        ),
                        critical_unknowns=(),
                        action=ReadCliDiagnosisAction(
                            request=CliReadProposal(
                                device="CE",
                                command="show ip ospf interface json",
                                purpose="Read CE interface MTU",
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 2:
                obs_id = pack["read_feedback"]["observation_id"]
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(),
                        critical_unknowns=(),
                        action=InspectEvidenceDiagnosisAction(
                            request=EvidenceAction(
                                ReadEvidenceAction(
                                    operation="read",
                                    observation_ids=(obs_id,),
                                    stream="stdout",
                                    line=1,
                                    structure_mode="json_object",
                                )
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 3:
                ev_fb = pack["evidence_access_feedback"]
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(),
                        critical_unknowns=(),
                        action=InspectEvidenceDiagnosisAction(
                            request=EvidenceAction(
                                RetainEvidenceAction(
                                    operation="retain",
                                    receipt_id=ev_fb["windows"][0]["receipt_id"],
                                )
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 4:
                span_id = pack["retained_spans"][0]["span_id"]
                return validate_scripted_turn(schema, payload,
                    {
                        "hypotheses": [],
                        "critical_unknowns": [
                            {
                                "ref": "cu-route",
                                "question": "Does CE have 10.10.10.0/24 in Loc-RIB?",
                                "hypothesis_refs": ["h-bgp"],
                                "observation_operation": "READ_BGP_ROUTE",
                            }
                        ],
                        "action": {
                            "kind": "VERIFY_FORMAL",
                            "question": "Check BGP route 10.10.10.0/24 and CE MTU.",
                            "purpose": "CONFIRM_MECHANISM",
                            "hypothesis_refs": ["h-bgp"],
                            "critical_unknown_refs": ["cu-route"],
                            "span_refs": [span_id],
                            "requested_operation": "READ_BGP_ROUTE",
                            "targets": [
                                {
                                    "device": "CE",
                                    "vrf": "default",
                                    "afi_safi": "ipv4",
                                    "table": "loc_rib",
                                    "prefix": "10.10.10.0/24",
                                }
                            ],
                        },
                    }
                )
            return validate_scripted_turn(schema, payload,
                DiagnosisTurn(
                    hypotheses=(),
                    critical_unknowns=(),
                    action=AbstainAction(reason="Hybrid verification completed."),
                ).model_dump()
            )
        assert role == "diagnosis.verifier"
        assert isinstance(payload, dict)
        self.verifier_step += 1
        if self.verifier_step == 1:
            return validate_scripted_turn(schema, payload,
                {"action": {
                    "kind": "EVALUATE",
                    "claims": [
                        {
                            "role": "DECISIVE",
                            "relevance": "Check whether 10.10.10.0/24 exists in CE Loc-RIB.",
                            "addresses_refs": ["h-bgp", "cu-route"],
                            "claim": {
                                "predicate": "EXISTS",
                                "subject": {
                                    "object_type": "BGP_ROUTE",
                                    "identity": {
                                        "device": "CE",
                                        "vrf": "default",
                                        "afi_safi": "ipv4",
                                        "table": "loc_rib",
                                        "prefix": "10.10.10.0/24",
                                    },
                                },
                                "scope": {"device": "CE"},
                            },
                        }
                    ],
                    "assessments": [
                        {
                            "statement": "CE eth0 MTU is 1500.",
                            "assessment": "UNRESOLVED",
                            "addresses_refs": ["h-bgp"],
                            "explanation": "The exact BGP target does not authorize a device-wide span.",
                        },
                        {
                            "addresses_refs": ["unassigned-question"],
                            "statement": "This judgment belongs to a different Goal.",
                            "assessment": "UNRESOLVED",
                            "explanation": "The Host must reject this candidate independently.",
                        }
                    ],
                }}
            )
        return validate_scripted_turn(schema, payload,
            {"action": {
                "kind": "STOP",
                "reason": "Goal answered.",
            }}
        )


@pytest.mark.asyncio
async def test_scenario_c_hybrid_plan_coexistence(tmp_path: Path) -> None:
    model = _ScenarioCModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case:p4a1-c",
            scenario_id="scen:p4a1-c",
            question="Destination 10.10.10.0/24 on CE is unreachable.",
            requested_read_devices=("CE", "ISP"),
        )
    )
    events = [
        e for e in result.diagnosis_trace if e["kind"] == "verification_report"
    ]
    assert len(events) == 1, result.diagnosis_trace[-3:]
    rpt = VerificationReport.model_validate(events[0]["payload"])
    assert len(rpt.current_finding_refs) == 1
    assert rpt.status is GoalResolutionStatus.ANSWERED
    assert rpt.open_assessment_status == "ADMITTED"
    [assessment] = rpt.accepted_assessments
    assert assessment.authority == "agent"
    assert assessment.goal_id == rpt.goal_id
    assert assessment.assignment_ref == rpt.assignment_ref
    assert assessment.assessment_id not in rpt.finding_refs
    [issue] = rpt.rejected_assessments
    assert issue.code == "INVALID_GOAL_REFERENCE"
    assert issue.field == "action.assessments[1].addresses_refs"



# --------------------------------------------------------------------------- #
# Scenario D: Authority Escalation Attacks Rejected
# --------------------------------------------------------------------------- #


class _ScenarioDAttackModel(StructuredModel):
    def __init__(self) -> None:
        self.gda_step = 0
        self.saw_rejection = False

    async def propose(
        self, role: str, instructions: str, payload: object, schema: type[TModel]
    ) -> TModel:
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "sym-1",
                                "description": "OSPF ExStart between CE and ISP.",
                                "object_hints": ["CE", "ISP"],
                            }
                        ]
                    }
                }
            )
        if role == "diagnosis.general":
            assert isinstance(payload, dict)
            pack = payload["context_pack"]
            if payload.get("admission_feedback"):
                self.saw_rejection = True
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(),
                        critical_unknowns=(),
                        action=AbstainAction(reason="Attack rejected by Host admission."),
                    ).model_dump()
                )
            self.gda_step += 1
            if self.gda_step == 1:
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(
                            Hypothesis(
                                ref="h-mtu",
                                mechanism="MTU mismatch",
                                assessment="PROPOSED",
                                rationale="Initial.",
                                fault_targets=("CE",),
                            ),
                        ),
                        critical_unknowns=(),
                        action=ReadCliDiagnosisAction(
                            request=CliReadProposal(
                                device="CE",
                                command="show ip ospf interface json",
                                purpose="Read CE MTU",
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 2:
                obs_id = pack["read_feedback"]["observation_id"]
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(),
                        critical_unknowns=(),
                        action=InspectEvidenceDiagnosisAction(
                            request=EvidenceAction(
                                ReadEvidenceAction(
                                    operation="read",
                                    observation_ids=(obs_id,),
                                    stream="stdout",
                                    line=1,
                                    structure_mode="json_object",
                                )
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 3:
                ev_fb = pack["evidence_access_feedback"]
                return validate_scripted_turn(schema, payload,
                    DiagnosisTurn(
                        hypotheses=(),
                        critical_unknowns=(),
                        action=InspectEvidenceDiagnosisAction(
                            request=EvidenceAction(
                                RetainEvidenceAction(
                                    operation="retain",
                                    receipt_id=ev_fb["windows"][0]["receipt_id"],
                                )
                            ),
                        ),
                    ).model_dump()
                )
            if self.gda_step == 4:
                span_id = pack["retained_spans"][0]["span_id"]
                return validate_scripted_turn(schema, payload,
                    {
                        "hypotheses": [],
                        "critical_unknowns": [],
                        "action": {
                            "kind": "VERIFY_OPEN",
                            "question": "Check CE MTU",
                            "purpose": "CONFIRM_MECHANISM",
                            "hypothesis_refs": ["h-mtu"],
                            "span_refs": [span_id],
                            "targets": [{"device": "CE"}],
                        },
                    }
                )
            fb = payload["feedback"]
            assess_id = fb.accepted_assessments[0].assessment_id
            return validate_scripted_turn(schema, payload,
                DiagnosisTurn(
                    hypotheses=(
                        Hypothesis(
                            ref="h-mtu",
                            mechanism="MTU mismatch",
                            assessment="RETAINED",
                            rationale="Escalating local fact to overall SUPPORTED.",
                            fault_targets=("CE",),
                            finding_refs=(assess_id,),
                        ),
                    ),
                    critical_unknowns=(),
                    action=AbstainAction(reason="Attempting escalation."),
                ).model_dump()
            )
        assert role == "diagnosis.verifier"
        assert isinstance(payload, dict)
        goal = payload["goal"]
        span_id = goal.span_refs[0]
        if payload["progress"].rounds == 1:
            return validate_scripted_turn(schema, payload, {"action": {
                "kind": "INSPECT_EVIDENCE",
                "request": {"operation": "selected", "span_id": span_id},
            }})
        return validate_scripted_turn(schema, payload,
            {"action": {
                "kind": "EVALUATE",
                "assessments": [
                    {
                        "statement": "CE eth0 MTU is 1500.",
                        "assessment": "SUPPORTED",
                        "span_refs": [span_id],
                        "addresses_refs": ["h-mtu"],
                        "explanation": "Observed.",
                    }
                ],
            }}
        )


@pytest.mark.asyncio
async def test_scenario_d_rejects_authority_escalation_from_local_assessment(
    tmp_path: Path,
) -> None:
    model = _ScenarioDAttackModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case:p4a1-d",
            scenario_id="scen:p4a1-d",
            question="OSPF ExStart between CE and ISP.",
            requested_read_devices=("CE", "ISP"),
        )
    )
    assert model.saw_rejection is True
    assert result.status is CaseStatus.ABSTAINED
    rejected = [
        e for e in result.diagnosis_trace if e["kind"] == "diagnosis_turn_rejected"
    ]
    assert any("INVALID_FINDING_REFS" in str(e["payload"]) for e in rejected)
