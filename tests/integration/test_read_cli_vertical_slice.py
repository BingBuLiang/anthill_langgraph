"""End-to-end vertical slice for SDO-P1 read_cli through VerificationCaseApplication."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

import pytest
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
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    CriticalUnknown,
    DiagnosisProposal,
    HypothesisUpdate,
    InspectEvidenceDiagnosisAction,
    QuestionDisposition,
    ReadCliDiagnosisAction,
)
from anthill.network.capabilities import READ_BGP_ROUTE, READ_DEVICE_CONFIG
from anthill.network.environment import LabEnvironment

TModel = TypeVar("TModel", bound=BaseModel)

LAB = "sdo-p1-e2e"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "d" * 64
NODES = frozenset({"CE", "ISP"})

OSPF_NEIGHBOR_OUTPUT = json.dumps(
    {"neighbors": {"10.0.0.2": [{"nbrState": "Init/DROther", "ifaceName": "eth0"}]}}
)
OSPF_IFACE_OUTPUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "helloInterval": 10, "deadInterval": 40}}}
)


class _ScriptedDiagnosisModel(StructuredModel):
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.general_step = 0

    async def propose(
        self,
        role: str,
        instructions: str,
        payload: object,
        schema: type[TModel],
    ) -> TModel:
        if role == "diagnosis.scoping":
            return schema.model_validate({
                "goal": {
                    "symptoms": [
                        {
                            "symptom_id": "sym-1",
                            "description": (
                                "OSPF adjacency between CE and ISP is not reaching Full."
                            ),
                        }
                    ]
                },
            })
        assert role == "diagnosis.general"
        assert isinstance(payload, dict)
        self.calls.append(payload)
        self.general_step += 1
        pack = payload["context_pack"]
        spans = pack.get("retained_spans", [])
        step = self.general_step

        if step == 1:
            # Exploratory read_cli BEFORE any hypothesis is formed
            turn = DiagnosisProposal(
                hypotheses=(),
                critical_unknowns=(),
                action=ReadCliDiagnosisAction(
                    request=CliReadProposal(
                        device="CE",
                        command="show ip ospf neighbor json",
                        purpose=(
                            "Inspect OSPF neighbor state on CE without a registered OSPF capability"
                        ),
                    ),
                ),
            )
        elif step == 2:
            obs_id = pack["read_feedback"]["observation_id"]
            turn = DiagnosisProposal(
                hypotheses=(HypothesisUpdate(
                    ref="h_ospf_init", mechanism="The adjacency may be stuck before Full.",
                    rationale="Use the captured neighbor details to distinguish adjacency states.",
                ),),
                critical_unknowns=(CriticalUnknown(
                    ref="q-adjacency", question="What adjacency state does CE report?",
                    hypothesis_refs=("h_ospf_init",),
                ),),
                action=InspectEvidenceDiagnosisAction(
                    investigate_question="q-adjacency",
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
        elif step == 3:
            ev_fb = pack.get("evidence_access_feedback") or {}
            assert pack["question_result"]["link"]["question_ref"] == "q-adjacency"
            assert pack["question_result"]["requires_disposition"]
            turn = DiagnosisProposal(
                hypotheses=(),
                critical_unknowns=(),
                question_dispositions=(QuestionDisposition(
                    outcome="OPEN", reason="Retain the specific neighbor output before citing it.",
                ),),
                action=InspectEvidenceDiagnosisAction(
                    request=EvidenceAction(
                        RetainEvidenceAction(
                            operation="retain",
                            receipt_id=ev_fb["windows"][0]["receipt_id"],
                        )
                    ),
                ),
            )
        elif step == 4:
            # Second command in the same reviewed family -> zero new Capabilities/Schemas/Parsers
            turn = DiagnosisProposal(
                hypotheses=(),
                critical_unknowns=(),
                question_dispositions=(QuestionDisposition(
                    outcome="ANSWERED", answer="The captured neighbor is in Init/DROther.",
                    reason="The retained neighbor output identifies its adjacency state.",
                    basis_refs=(spans[0]["span_id"],),
                ),),
                action=ReadCliDiagnosisAction(
                    investigate_question="q-adjacency",
                    request=CliReadProposal(
                        device="CE",
                        command="show ip ospf interface json",
                        purpose="Check OSPF interface parameters on CE",
                    ),
                ),
            )
        else:
            span_refs = tuple(s["span_id"] for s in spans)
            turn = DiagnosisProposal(
                hypotheses=(
                    HypothesisUpdate(
                        ref="h_ospf_init",
                        mechanism="OSPF neighbor 10.0.0.2 on CE eth0 is stuck in Init/DROther",
                        rationale="Observed raw CLI output retained as EvidenceSpan",
                        span_refs=span_refs,
                        fault_targets=("CE",),
                    ),
                ),
                critical_unknowns=(),
                action=AbstainAction(reason="The candidate needs an applicable Checker."),
            )
        return schema.model_validate(turn.model_dump(mode="json"))


def _fake_ospf_docker(tmp_path: Path) -> Path:
    script = tmp_path / "fake_docker_ospf.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"NEIGH = {OSPF_NEIGHBOR_OUTPUT!r}\n"
        f"IFACE = {OSPF_IFACE_OUTPUT!r}\n"
        "args = sys.argv[1:]\n"
        "if '--host' in args:\n"
        "    idx = args.index('--host')\n"
        "    args = args[idx+2:]\n"
        "cmd = args[0]\n"
        "if cmd == 'info':\n"
        "    print(json.dumps('eng-p1'))\n"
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
        "        sys.stdout.write(IFACE)\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


@pytest.mark.asyncio
async def test_read_cli_vertical_slice_through_application(tmp_path: Path) -> None:
    docker_cli = _fake_ospf_docker(tmp_path)
    store = SQLiteDomainStore(tmp_path / "case.db")
    model = _ScriptedDiagnosisModel()
    app = VerificationCaseApplication(
        environment=LabEnvironment(
            lab_name=LAB,
            docker_endpoint=ENDPOINT,
            engine_id="eng-p1",
            docker_cli=str(docker_cli),
        ),
        domain_store=store,
        host_policy=HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}),
            allowed_operations=frozenset({READ_CLI, READ_BGP_ROUTE, READ_DEVICE_CONFIG}),
        ),
        discovery_reads=0,
        allow_model_raw_output=True,
        model_factory=lambda _trace: model,
        quotas={
            BudgetResource.NETWORK_READ: 4,
            BudgetResource.ARCHIVE_SCAN_BYTES: 10000,
            BudgetResource.MODEL_RAW_BYTES: 10000,
        },
    )
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case-ospf-p1",
            scenario_id="sdo-p1-ospf",
            question="OSPF adjacency between CE and ISP is not reaching Full.",
            requested_read_devices=("CE", "ISP"),
        ),
    )

    assert result.status is CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        observations = tx.observations("case-ospf-p1")
        evidence = tx.evidence("case-ospf-p1")
        spans = tx.spans("case-ospf-p1")

    # Two distinct CLI commands ran through the single generic READ_CLI contract
    assert len(observations) == 2
    assert all(obs.operation == READ_CLI for obs in observations)
    assert [obs.payload["executed_command"] for obs in observations] == [
        "show ip ospf neighbor json",
        "show ip ospf interface json",
    ]
    assert all(obs.raw_archive_status == "AVAILABLE" for obs in observations)
    assert all(obs.normalization_status == "UNSUPPORTED" for obs in observations)

    # Raw CLI NEVER creates deterministic Evidence or Findings
    assert evidence == ()
    assert len(spans) == 1
    linked_accesses = [e["payload"]["question_result"] for e in result.diagnosis_trace
                       if e["kind"] == "evidence_access" and "question_result" in e["payload"]]
    first, retained = linked_accesses
    assert first["link"]["question_id"] == retained["link"]["question_id"]
    assert first["observation_refs"] == retained["observation_refs"]
    assert retained["span_refs"] == [spans[0].span_id]
    question = result.context_pack.epistemic_state.critical_unknowns[0]
    assert question.disposition == "ANSWERED"
    assert question.status == "OPEN"
    assert result.diagnosis_result is None
    assert result.partial_diagnosis is not None
    assert result.partial_diagnosis["candidate_hypotheses"] == ["h_ospf_init"]
    assert result.partial_diagnosis["current_findings"] == {}
