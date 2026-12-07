"""Pilot-A replay & vertical integration tests for runtime contract remediation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from gda_fixtures import validate_scripted_turn
from native_tool_fixture import native_call, native_payload
from pydantic import BaseModel
from test_p4_a_1_vertical_slices import inspect_stdout

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseStatus, DiagnosisGoal, TaskContract
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpistemicStateSummary,
    EvidenceSummary,
    FindingSummary,
    HypothesisStateSummary,
    PackContextNeeds,
    PackTopology,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.scopes import ScopeReadiness
from anthill.network.capabilities import (
    READ_DEVICE_CONFIG,
)
from anthill.network.environment import LabEnvironment

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

_TIME = datetime(2026, 11, 27, tzinfo=UTC)
_LAB = "ebgp-evidence-p0"
_ENDPOINT = "unix:///tmp/anthill-docker.sock"
_ENGINE_ID = "engine:pilot-a"
_CID = "a" * 64


def _local_scenario() -> dict[str, object]:
    return {
        "endpoint": _ENDPOINT,
        "info": {"stdout": json.dumps(_ENGINE_ID)},
        "ps": {"stdout": json.dumps([f"clab-{_LAB}-ce", _LAB, "ce"]) + "\n"},
        "inspect": {
            "stdout": json.dumps([
                _CID,
                f"/clab-{_LAB}-ce",
                "frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce",
                "running",
                _LAB,
                "ce",
            ])
        },
        "exec": {
            "stdout": json.dumps(
                {"vrfId": 0, "vrfName": "default", "tableVersion": 1, "routerId": "10.0.0.1", "localAS": 65010, "routes": {}}
            )
        },
    }


def _write_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_cli: Path) -> Path:
    for key in (
        "ANTHILL_NETWORK_MODE",
        "ANTHILL_CONTAINERLAB_NAME",
        "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID",
        "ANTHILL_DOCKER_CLI",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ANTHILL_NETWORK_MODE=containerlab\n"
        f"ANTHILL_CONTAINERLAB_NAME={_LAB}\n"
        f"ANTHILL_DOCKER_ENDPOINT={_ENDPOINT}\n"
        f"ANTHILL_DOCKER_ENGINE_ID={_ENGINE_ID}\n"
        f"ANTHILL_DOCKER_CLI={docker_cli}\n",
        encoding="utf-8",
    )
    return path


def _evidence(evidence_id: str, observation_id: str, *, device: str = "CE") -> EvidenceRecord:
    domain = f"{device}/config/bgp"
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id,
        case_id="case:pilot-a",
        subject_key=domain,
        fact={"kind": "device_config", "device": device},
        coverage=Coverage(
            domain=domain,
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(
            config_epoch="config:1",
            state_epoch="state:1",
            observed_at=_TIME,
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability=READ_DEVICE_CONFIG,
        parser_version="frr/test",
    )


def _task() -> TaskContract:
    return TaskContract(
        question="10.10.10.10 is unreachable.",
        goal=DiagnosisGoal.single_symptom("Reachability failure"),
        readable_devices={"CE", "CLIENT"},
    )


def _context_pack(
    *,
    case_id: str = "case:pilot-a",
    evidence_summary: tuple[EvidenceSummary, ...] = (),
    finding_summary: tuple[FindingSummary, ...] = (),
    hypotheses: tuple[HypothesisStateSummary, ...] = (),
) -> ContextPack:
    return ContextPack(
        case_id=case_id,
        diagnosis_goal=DiagnosisGoal.single_symptom("Reachability failure"),
        task_constraints=PackTaskConstraints(
            revision=0,
            readable_devices=("CE", "CLIENT"),
            denied_read_devices=(),
            excluded_fault_targets=(),
            allowed_operations=(),
            denied_operations=(),
        ),
        investigation_scope=PackScope(
            scope_id=f"scope:{case_id}:0",
            revision=0,
            readiness=ScopeReadiness.READY,
            readiness_detail="",
            observation_targets=("CE",),
            fault_search_targets=(),
            frontier_targets=(),
            protocol_domains=(),
            candidate_domains=(),
        ),
        target_epochs=ContextEpochs(config_epoch="config:1", state_epoch="state:1"),
        topology=PackTopology(),
        context_needs=PackContextNeeds(revision=0),
        evidence_summary=evidence_summary,
        finding_summary=finding_summary,
        available_capabilities=(),
        budget_stage="VERIFICATION",
        remaining_budget={},
        epistemic_state=EpistemicStateSummary(hypotheses=hypotheses),
    )


async def test_vertical_ordinary_revision_uses_direct_observation(
    tmp_path, fake_docker, monkeypatch
) -> None:
    """An ordinary priority update can use direct network evidence without Findings."""
    fake_docker.configure(_local_scenario())
    environment = LabEnvironment.from_env(
        dotenv_path=_write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "state.db")
    case_id = "case:pilot-a-vertical"
    roles: list[str] = []

    class Model:
        async def propose[T: BaseModel](self, role, instructions, payload, schema: type[T]) -> T:
            assert role == "diagnosis.scoping"
            return validate_scripted_turn(schema, payload, {
                "seed_hints": ["CE"],
            })

        async def propose_tools(self, role, instructions, messages, tools):
            roles.append(role)
            payload = native_payload(messages)
            pack = payload["context_pack"]
            rev = payload["diagnosis_revision"]
            if rev == 0:
                return native_call("read_network", {
                    "device": "CE", "operation": "READ_BGP_ROUTE",
                    "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
                    "args": {"prefix": "10.10.10.10/32", "semantics": "exact_prefix"},
                    "purpose": "Check CE Loc-RIB before forming a hypothesis.",
                })
            [row] = pack["evidence_summary"]
            if rev == 1:
                return native_call("inspect_evidence", {"request": inspect_stdout(row["observation_id"])["request"]})
            if rev == 2:
                return native_call("propose_hypotheses", {"hypotheses": [{
                    "ref": "local:H1", "mechanism": "Route missing on CE.",
                    "rationale": "The delivered local route lookup supports a scoped investigation.",
                    "basis_refs": ["receipt:" + payload["evidence_working_set"][0]["receipt_id"]],
                }]})
            if rev == 3:
                [h] = pack["epistemic_state"]["hypotheses"]
                return native_call("revise_hypothesis", {
                    "ref": h["ref"], "rationale": "The upstream cause needs investigation.",
                })
            return native_call("abstain", {"reason": "Upstream cause requires further evidence."})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
        allow_model_raw_output=True,
    ).start(
        StartDiagnosisCommand(
            case_id=case_id,
            scenario_id="pilot-a-vertical",
            question="10.10.10.10 is unreachable from CE.",
            requested_read_devices={"CE"},
        )
    )
    assert result.status is CaseStatus.ABSTAINED
    assert roles == ["diagnosis.general"] * 5
    assert result.context_pack is not None
    assert result.context_pack.evidence_summary
    assert not result.context_pack.finding_summary
    hypothesis = result.context_pack.epistemic_state.hypotheses[0]
    assert hypothesis.rationale == "The upstream cause needs investigation."
    assert hypothesis.mechanism_version == 1
