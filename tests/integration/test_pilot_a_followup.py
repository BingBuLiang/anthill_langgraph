"""Pilot-A Follow-up regression and vertical integration tests (AF1-AF5)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from gda_fixtures import validate_scripted_turn
from native_tool_fixture import native_call, native_payload
from pydantic import BaseModel, ValidationError

from gda_fixtures import verifier_evidence_feedback

from anthill.case.application import VerificationCaseApplication
from anthill.case.context_pack import aggregate_hypothesis_lineage
from anthill.case.orchestration.diagnosis import _bind_hypothesis_updates
from anthill.case.orchestration.epistemic_state import HypothesisSnapshot
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseStatus
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import EpochMatch, FindingSummary
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.findings import VerificationFinding
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
from anthill.infrastructure.agent_backends.structured_openai import _validation_detail
from anthill.network.capabilities import READ_DEVICE_CONFIG
from anthill.network.containerlab import ContainerlabTopology, DockerExecTransport
from anthill.network.environment import ContainerlabSession, LabEnvironment

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

_LAB = "ebgp-evidence-p0"
_ENDPOINT = "unix:///tmp/anthill-docker.sock"
_ENGINE_ID = "engine:pilot-a-followup"
_CID = "c" * 64
_TIME = datetime(2026, 11, 27, tzinfo=UTC)


def _local_scenario() -> dict[str, object]:
    return {
        "endpoint": _ENDPOINT,
        "info": {"stdout": json.dumps(_ENGINE_ID)},
        "ps": {
            "stdout": "\n".join([
                json.dumps([f"clab-{_LAB}-ce", _LAB, "ce"]),
                json.dumps([f"clab-{_LAB}-client", _LAB, "client"]),
            ]) + "\n"
        },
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
            "stdout": json.dumps({
                "vrfId": 0, "vrfName": "default", "tableVersion": 1,
                "routerId": "10.0.0.1", "defaultLocPrf": 100, "localAS": 65010,
                "totalPrefixCounter": 0, "routes": {},
            })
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


def test_af1_evidence_action_discriminated_union_and_precise_errors() -> None:
    """AF1 & AF5: EvidenceAction uses discriminated union and yields precise field errors."""
    schema = DiagnosisTurn.model_json_schema()
    ea_def = schema["$defs"]["EvidenceAction"]
    assert "oneOf" in ea_def
    assert ea_def["discriminator"]["propertyName"] == "operation"

    # Mutually exclusive byte_range + line in read
    with pytest.raises(ValidationError) as exc_info:
        DiagnosisTurn.model_validate({
            "hypotheses": [],
            "critical_unknowns": [],
            "action": {
                "kind": "INSPECT_EVIDENCE",
                "request": {
                    "operation": "read",
                    "observation_ids": ["obs:1"],
                    "stream": "stdout",
                    "byte_range": [0, 800],
                    "line": 1,
                },
            },
        })
    details = _validation_detail(exc_info.value)
    assert details[0]["error_type"] == "evidence_read_window_conflict"
    assert details[0]["field_path"] == "action.INSPECT_EVIDENCE.request.read.byte_range"
    assert "byte_range or line" in str(details[0]["message"])

    # Foreign field (receipt_id) on read
    with pytest.raises(ValidationError) as exc_foreign:
        DiagnosisTurn.model_validate({
            "hypotheses": [],
            "critical_unknowns": [],
            "action": {
                "kind": "INSPECT_EVIDENCE",
                "request": {
                    "operation": "read",
                    "observation_ids": ["obs:1"],
                    "stream": "stdout",
                    "byte_range": [0, 800],
                    "receipt_id": "rcpt:1",
                },
            },
        })
    foreign_details = _validation_detail(exc_foreign.value, schema)
    assert foreign_details[0]["error_type"] == "extra_forbidden"
    assert "receipt_id" in str(foreign_details[0]["field_path"])
    assert "Allowed fields" in str(foreign_details[0]["message"])

    # Valid actions across all 9 operations
    for payload in (
        {"operation": "list_observations", "device": "CE"},
        {"operation": "search", "observation_ids": ["obs:1"], "stream": "stdout", "query": "FROM-ISP"},
        {"operation": "read", "observation_ids": ["obs:1"], "stream": "stdout", "byte_range": [0, 800]},
        {"operation": "inspect", "ref": "span:1"},
        {"operation": "inspect", "ref": "ev:1"},
        {"operation": "query_topology", "mode": "GET_RELATION_DETAIL", "relation_ref": "rel:1"},
        {"operation": "query_topology", "mode": "GET_RELATIONS", "device": "CE"},
        {"operation": "query_topology", "mode": "FIND_PATH", "path_goal": {"kind": "TOPOLOGICAL", "start": {"object_type": "DEVICE", "identity": {"device": "CE"}}, "target": {"object_type": "DEVICE", "identity": {"device": "ORIGIN"}}}},
    ):
        action = EvidenceAction.model_validate(payload)
        assert action.operation == payload["operation"]


def test_hypothesis_patch_does_not_inherit_formal_support():
    from anthill.contracts.context_pack import ContextPack, HypothesisBasis
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal

    previous = HypothesisSnapshot(
        ref="H1", assessment="SUPPORTED", rationale="Prior evidence suggests a filter.",
        supports=(HypothesisBasis(meaning="Earlier result", basis_ids=("vf-1",)),),
        fault_targets=("CE",), mechanism="A policy could filter the route.",
        revision=1,
    )
    reply = DiagnosisProposal.model_validate({
        "hypotheses": [{"ref": "H1", "investigation_priority": "DEPRIORITIZED"}],
        "action": {"kind": "ABSTAIN", "reason": "More evidence is needed."},
    })
    context = ContextPack.model_construct(evidence_summary=(), finding_summary=())
    resolved = _bind_hypothesis_updates(reply, {"H1": previous}, context)
    (row,) = resolved.hypotheses
    assert row.mechanism == previous.mechanism
    assert row.fault_targets == previous.fault_targets
    assert row.investigation_priority == "DEPRIORITIZED"
    assert row.assessment == "RETAINED"
    assert row.supports[0].basis_ids == ()
    assert resolved.action.reason == "More evidence is needed."
    schema = DiagnosisProposal.model_json_schema()["$defs"]["HypothesisUpdate"]["properties"]
    assert {"assessment", "assessment_basis_refs"}.isdisjoint(schema)
    assert schema["evidence_assessment"]


def test_af3_partial_shared_roots_preserve_lineage_dependency() -> None:
    """AF3: Partial shared roots (O1 in both F1 and F2) preserve shared source count accurately."""
    e1 = EvidenceRecord(
        evidence_id="ev:1",
        observation_id="obs:1",
        case_id="case:af3",
        subject_key="CE/config/bgp",
        fact={"kind": "device_config"},
        coverage=Coverage(
            domain="CE/config/bgp",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(config_epoch="c1", state_epoch="s1", observed_at=_TIME),
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability=READ_DEVICE_CONFIG,
        parser_version="frr/test",
    )
    e2 = e1.model_copy(update={"evidence_id": "ev:2", "observation_id": "obs:2"})
    claim = AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": "CE", "peer": "192.0.2.6", "vrf": "default"},
        ),
        scope=ClaimScope(device="CE"),
    )
    f1 = VerificationFinding(
        finding_id="vf-1",
        claim_id="c1",
        evaluation=EvaluationContext(config_epoch="c1", state_epoch="s1", checker_model_version="v1"),
        predicate_truth=TruthValue.TRUE,
        assertion_truth=TruthValue.TRUE,
        evidence_refs=["ev:1"],
        checker_version="v1",
    )
    f2 = f1.model_copy(update={"finding_id": "vf-2", "evidence_refs": ["ev:1", "ev:2"]})
    summaries = (
        FindingSummary(claim=claim, finding=f1, epoch_match=EpochMatch.MATCH),
        FindingSummary(claim=claim, finding=f2, epoch_match=EpochMatch.MATCH),
    )
    (proj,) = aggregate_hypothesis_lineage({"H1": ("vf-1", "vf-2")}, summaries, [e1, e2])
    assert proj.lineage.source_observation_count == 2
    assert proj.lineage.evidence_count == 2


async def test_af4_capability_probe_respects_case_authorized_devices(
    tmp_path, fake_docker, monkeypatch
) -> None:
    """AF4: probe_device_capabilities only probes devices authorized by the Case."""
    fake_docker.configure(_local_scenario())
    env = LabEnvironment.from_env(dotenv_path=_write_dotenv(tmp_path, monkeypatch, fake_docker.binary))
    session = ContainerlabSession(
        topology=ContainerlabTopology(_LAB, frozenset({"CE", "CLIENT"})),
        transport=DockerExecTransport(env.docker_endpoint, executable=env.docker_cli),
    )
    probed = await session.probe_device_capabilities(devices={"CE"})
    assert "CE" in probed.topology.device_capabilities
    assert "CLIENT" not in probed.topology.device_capabilities
    inspect_targets = [c[-1] for c in fake_docker.calls() if "inspect" in c]
    assert all("client" not in t for t in inspect_targets)


async def test_af2_vertical_omitted_assessment_with_direct_evidence_conclusion(
    tmp_path, fake_docker, monkeypatch
) -> None:
    """An ordinary hypothesis may omit its assessment while consuming an independent HVA result."""
    fake_docker.configure(_local_scenario())
    environment = LabEnvironment.from_env(
        dotenv_path=_write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "state.db")
    case_id = "case:af-vertical"

    class Model:
        async def propose[T: BaseModel](self, role, instructions, payload, schema: type[T]) -> T:
            assert role == "diagnosis.scoping"
            return validate_scripted_turn(schema, payload, {"goal": {"symptoms": [{
                "symptom_id": "sym-1", "description": "10.10.10.10 is unreachable from CE.",
            }]}})

        async def propose_tools(self, role, instructions, messages, tools):
            payload = native_payload(messages)
            if role == "diagnosis.verifier":
                [record] = payload["context"]["evidence_summary"]
                if not verifier_evidence_feedback(payload, messages):
                    return native_call("inspect_evidence", {"request": {
                        "operation": "inspect", "ref": record["evidence_id"],
                    }})
                feedback = verifier_evidence_feedback(payload, messages)
                assert not feedback.get("windows")
                projection = feedback["normalized_evidence"]
                assert projection["fact"]["requested_prefix"] == "10.10.10.10/32"
                assert projection["fact"]["presence"] == "ABSENT"
                update = native_call("submit_verification_update", {"assessments": [{
                    "ref": "local:route", "subject": "current_goal",
                    "judgment": "SUPPORTED", "basis_refs": [projection["evidence_id"]],
                    "rationale": "The exact host lookup returns an empty route collection.",
                }]})
                update["tool_calls"].extend(native_call(
                    "report", {"assessment_refs": ["local:route"]}, call_id="fixture-report",
                )["tool_calls"])
                return update
            rev = payload["diagnosis_revision"]
            pack = payload["context_pack"]
            target = {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"}
            if rev == 0:
                return native_call("read_network", {
                    "device": "CE", "operation": "READ_BGP_ROUTE",
                    "scope": {key: target[key] for key in ("vrf", "afi_safi", "table")},
                    "args": {"prefix": "10.10.10.10/32", "semantics": "exact_prefix"},
                    "purpose": "Check CE's local route for the destination.",
                })
            [record] = pack["evidence_summary"]
            ref = record["evidence_id"]
            if rev == 1:
                return native_call("inspect_evidence", {"request": {"operation": "inspect", "ref": ref}})
            if rev == 2:
                [window] = payload["evidence_working_set"]
                assert json.loads(window["text"])["routes"] == {}
                return native_call("submit_reasoning_update", {"hypotheses": [{
                    "ref": "local:H1", "mechanism": "Route missing on CE.",
                    "rationale": "The exact local lookup returned an empty route collection.",
                    "fault_targets": ["CE"],
                    "supports": [{"meaning": "Observed local route lookup.", "basis_ids": [ref]}],
                }]})
            if rev == 3:
                return native_call(
                    "verify_open",
                    {
                        "goal": {
                            "mode": "full_mechanism",
                            "hypothesis": "H1",
                            "investigation_focus": (
                                "Is the destination's exact route missing at CE?"
                            ),
                        },
                        "targets": [{**target, "prefix": "10.10.10.10/32"}],
                    },
                )
            if rev == 4:
                [claim] = payload["feedback"]["current_assessment_refs"]
                return native_call("submit_reasoning_update", {"hypotheses": [{
                    "ref": "H1", "supports": [{
                        "meaning": "The independent lookup assessment supports the local mechanism.",
                        "basis_ids": [claim],
                    }],
                }]})
            return native_call("conclude", {
                "selected_hypotheses": ["H1"],
                "anchors": [{"hypothesis_ref": "H1", "kind": "NON_CONFIGURATION",
                             "device": "CE", "localization": "CE Loc-RIB lookup for 10.10.10.10",
                             "evidence_ref": ref, "contribution": "No exact route is present."}],
                "causal_adequacy": {"rationale": "The route is absent on CE.", "evidence_refs": [ref]},
                "explained_symptoms": ["sym-1"],
            })

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0, model_factory=lambda _: Model(),
        allow_model_raw_output=True,
    ).start(
        StartDiagnosisCommand(
            case_id=case_id,
            scenario_id="pilot-a-followup-vertical",
            question="10.10.10.10 is unreachable from CE.",
            requested_read_devices={"CE"},
        )
    )
    assert result.status is CaseStatus.COMPLETED, result.diagnosis_trace[-5:]
    assert result.diagnosis_result is not None
    assert result.diagnosis_result.evidence_ids
    assert result.context_pack is not None
    hypothesis = result.context_pack.epistemic_state.hypotheses[0]
    assert hypothesis.assessment == "RETAINED"
    refs = {ref for binding in hypothesis.supports for ref in binding.basis_ids}
    assert any(ref.startswith("ev:") for ref in refs)
    assert any(ref.startswith("assess:") for ref in refs)
