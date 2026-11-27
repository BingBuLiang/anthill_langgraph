"""Pilot-A replay & vertical integration tests for runtime contract remediation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from anthill.case.application import VerificationCaseApplication
from anthill.case.context_pack import aggregate_hypothesis_lineage
from anthill.case.discovery_planning import plan_context_discovery
from anthill.case.inventory import DeviceCapabilityApplicability, attested_inventory
from anthill.case.orchestration.diagnosis import _review_turn
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, CaseStatus, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context import ContextNeed, ContextNeedKind, ContextNeedOrigin
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpistemicStateSummary,
    EpochMatch,
    EvidenceSummary,
    FindingSummary,
    HypothesisStateSummary,
    PackContextNeeds,
    PackNetworkContext,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.discovery import DiscoveryPlanStatus
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn, Hypothesis
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.infrastructure.agent_backends.structured_openai import _validation_detail
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    READ_DEVICE_CONFIG,
    containerlab_capabilities,
)
from anthill.network.context import initial_network_context
from anthill.network.environment import LabEnvironment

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
        network_context=PackNetworkContext(revision=0, relevant_relations=()),
        context_needs=PackContextNeeds(revision=0),
        evidence_summary=evidence_summary,
        finding_summary=finding_summary,
        available_capabilities=(),
        budget_stage="VERIFICATION",
        remaining_budget={},
        epistemic_state=EpistemicStateSummary(hypotheses=hypotheses),
    )


def test_replay_f1_normal_001_goal_schema_simplification_and_extra_field_detail() -> None:
    """Replay 1: Agent-facing goal omits Host-owned fields and reports extra causal_link_refs."""
    schema = DiagnosisTurn.model_json_schema()
    goal_props = schema["$defs"]["VerificationGoalProposal"]["properties"]
    for internal_field in (
        "goal_id",
        "case_id",
        "diagnosis_revision",
        "requested_scope_ref",
        "evaluation_context_ref",
        "causal_link_refs",
    ):
        assert internal_field not in goal_props

    with pytest.raises(ValidationError) as exc_info:
        DiagnosisTurn.model_validate({
            "hypotheses": [
                {"ref": "H1", "mechanism": "CE import policy", "rationale": "Route absent."}
            ],
            "critical_unknowns": [
                {
                    "ref": "CU1",
                    "question": "Does FROM-ISP deny 10.10.10.0/24?",
                    "hypothesis_refs": ["H1"],
                    "observation_operation": "READ_DEVICE_CONFIG",
                }
            ],
            "verify_hypothesis": {
                "requested_operation": "READ_DEVICE_CONFIG",
                "targets": [{"device": "CE"}],
                "goal": {
                    "question": "Check CE import policy.",
                    "purpose": "CONFIRM_MECHANISM",
                    "hypothesis_refs": ["H1"],
                    "critical_unknown_refs": ["CU1"],
                    "causal_link_refs": ["CU1"],
                },
            },
        })
    details = _validation_detail(exc_info.value)
    assert details[0]["error_type"] == "extra_forbidden"
    assert "causal_link_refs" in details[0]["field_path"]
    assert "causal_link_refs" in details[0]["message"]


def test_replay_non_terminal_finding_refs_actionable_feedback_and_retained_revision() -> None:
    """Replay 2: Evidence-grounded RETAINED update succeeds; STRENGTHENED without Findings gives actionable feedback."""
    ev = _evidence("ev:obs:1:bgp-route", "obs:1")
    ev_summary = EvidenceSummary(
        evidence_id=ev.evidence_id,
        observation_id=ev.observation_id,
        subject_key=ev.subject_key,
        fact=ev.fact,
        coverage=ev.coverage,
        version=ev.version,
        origin=ev.origin,
        parser_version="frr/test",
        semantic_model_version=None,
        epoch_match=EpochMatch.MATCH,
        active=True,
    )
    pack = _context_pack(
        evidence_summary=(ev_summary,),
        hypotheses=(
            HypothesisStateSummary(
                ref="H1",
                assessment="PROPOSED",
                mechanism="CE import policy filters 10.10.10.0/24",
                rationale="Initial lead.",
                first_revision=0,
                last_revision=0,
            ),
        ),
    )
    task = _task()

    # Illegal upgrade without terminal Findings -> rejected with actionable feedback
    bad_turn = DiagnosisTurn(
        hypotheses=(
            Hypothesis(
                ref="H1",
                mechanism="CE import policy filters 10.10.10.0/24",
                assessment="STRENGTHENED",
                rationale="Control prefix 10.20.20.10/32 is present while 10.10.10.10/32 is absent.",
                evidence_refs=(ev.evidence_id,),
            ),
        ),
        critical_unknowns=(),
        abstain="placeholder",
    )
    verdict = _review_turn(
        bad_turn, context=pack, task=task, known_hypotheses={"H1"}, revision=1, required_stop=None
    )
    assert verdict is not None
    assert verdict.reason.startswith("NON_TERMINAL_FINDING_REFS")
    assert isinstance(verdict.feedback, dict)
    assert verdict.feedback["code"] == "NON_TERMINAL_FINDING_REFS"
    assert verdict.feedback["field_path"] == "hypotheses[0].assessment"
    assert verdict.feedback["hypothesis_ref"] == "H1"
    assert verdict.feedback["allowed_assessments"] == ["RETAINED"]
    assert verdict.feedback["committed"] is False

    # Legal revision under RETAINED citing Evidence -> accepted
    good_turn = DiagnosisTurn(
        hypotheses=(
            Hypothesis(
                ref="H1",
                mechanism="CE import policy filters 10.10.10.0/24",
                assessment="RETAINED",
                rationale="Control prefix 10.20.20.10/32 is present while 10.10.10.10/32 is absent.",
                evidence_refs=(ev.evidence_id,),
            ),
        ),
        critical_unknowns=(),
        abstain="placeholder",
    )
    assert (
        _review_turn(
            good_turn,
            context=pack,
            task=task,
            known_hypotheses={"H1"},
            revision=1,
            required_stop=None,
        )
        is None
    )


def test_replay_struct_multihop_003_complementary_premises_same_observation() -> None:
    """Replay 3: Complementary distinct claims from one observation are allowed; same-claim corroboration is rejected."""
    e1 = _evidence("ev:obs:a219:binding", "obs:a219")
    e2 = _evidence("ev:obs:a219:policy", "obs:a219")
    claim_binding = AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": "CE", "peer": "192.0.2.6", "vrf": "default"},
        ),
        scope=ClaimScope(device="CE"),
    )
    claim_policy = AtomicClaim(
        predicate=PredicateName.POLICY_EVALUATES_TO,
        subject=ObjectRef(
            object_type=ObjectType.ROUTING_POLICY,
            identity={"device": "CE", "policy_name": "FROM-ISP", "stage": "bgp_import"},
        ),
        args={"input_prefix": "10.10.10.0/24"},
        scope=ClaimScope(device="CE"),
    )
    f_binding = VerificationFinding(
        finding_id="vf-binding",
        claim_id="claim:binding",
        evaluation=EvaluationContext(
            config_epoch="config:1", state_epoch="state:1", checker_model_version="bgp-1"
        ),
        predicate_truth=TruthValue.TRUE,
        assertion_truth=TruthValue.TRUE,
        evidence_refs=[e1.evidence_id],
        checker_version="bgp-1",
    )
    f_policy = VerificationFinding(
        finding_id="vf-policy",
        claim_id="claim:policy",
        evaluation=EvaluationContext(
            config_epoch="config:1", state_epoch="state:1", checker_model_version="bgp-1"
        ),
        predicate_truth=TruthValue.TRUE,
        assertion_truth=TruthValue.TRUE,
        evidence_refs=[e2.evidence_id],
        checker_version="bgp-1",
    )
    summaries = (
        FindingSummary(claim=claim_binding, finding=f_binding, epoch_match=EpochMatch.MATCH),
        FindingSummary(claim=claim_policy, finding=f_policy, epoch_match=EpochMatch.MATCH),
    )
    hyp = Hypothesis(
        ref="H1",
        mechanism="FROM-ISP bound to 192.0.2.6 denies 10.10.10.0/24",
        assessment="SUPPORTED",
        rationale="Both binding and policy evaluation hold.",
        finding_refs=("vf-binding", "vf-policy"),
    )
    lineage = aggregate_hypothesis_lineage(
        {"H1": hyp.finding_refs}, summaries, [e1, e2]
    )
    # Source count remains 1 (no inflation of independent sources)
    assert lineage[0].lineage.source_observation_count == 1
    pack = _context_pack(finding_summary=summaries)
    turn = DiagnosisTurn(hypotheses=(hyp,), critical_unknowns=(), abstain="placeholder")
    verdict = _review_turn(
        turn,
        context=pack,
        task=_task(),
        known_hypotheses={"H1"},
        revision=2,
        required_stop=None,
        hypothesis_lineage=lineage,
    )
    assert verdict is None

    # Negative control: two Findings for the SAME claim from one observation -> still rejected
    f_dup = f_binding.model_copy(update={"finding_id": "vf-binding-dup", "evidence_refs": [e2.evidence_id]})
    dup_summaries = (
        FindingSummary(claim=claim_binding, finding=f_binding, epoch_match=EpochMatch.MATCH),
        FindingSummary(claim=claim_binding, finding=f_dup, epoch_match=EpochMatch.MATCH),
    )
    dup_turn = DiagnosisTurn(
        hypotheses=(hyp.model_copy(update={"finding_refs": ("vf-binding", "vf-binding-dup")}),),
        critical_unknowns=(),
        abstain="placeholder",
    )
    dup_lineage = aggregate_hypothesis_lineage(
        {"H1": ("vf-binding", "vf-binding-dup")}, dup_summaries, [e1, e2]
    )
    dup_verdict = _review_turn(
        dup_turn,
        context=_context_pack(finding_summary=dup_summaries),
        task=_task(),
        known_hypotheses={"H1"},
        revision=2,
        required_stop=None,
        hypothesis_lineage=dup_lineage,
    )
    assert dup_verdict is not None
    assert dup_verdict.reason == "NON_INDEPENDENT_SOURCE"


def test_replay_discovery_skips_attested_unsupported_client_not_by_name() -> None:
    """Replay 5: Discovery skips BGP on unsupported device profile, never by hardcoded name."""
    case_id = "case:disc-cap"
    task = TaskContract(
        question="BGP route 10.10.10.10/32 unreachable",
        goal=DiagnosisGoal.single_symptom("Reachability failure"),
        readable_devices={"CE", "CLIENT"},
    )
    scope = InvestigationScope(
        scope_id="scope:disc",
        case_id=case_id,
        revision=0,
        observation_targets=("CE", "CLIENT"),
        protocol_domains=frozenset({"bgp"}),
        readiness=ScopeReadiness.READY,
    )
    need_client = ContextNeed(
        need_id="need:client",
        case_id=case_id,
        kind=ContextNeedKind.LOGICAL_RELATION,
        origin=ContextNeedOrigin.INITIAL_SCOPE,
        question="BGP peers on CLIENT",
        purpose="Discover BGP peers on CLIENT.",
        related_object_hints=("CLIENT",),
        source_refs=("scope:disc",),
    )
    need_ce = ContextNeed(
        need_id="need:ce",
        case_id=case_id,
        kind=ContextNeedKind.LOGICAL_RELATION,
        origin=ContextNeedOrigin.INITIAL_SCOPE,
        question="BGP peers on CE",
        purpose="Discover BGP peers on CE.",
        related_object_hints=("CE",),
        source_refs=("scope:disc",),
    )
    inventory = attested_inventory(
        lab_name="lab",
        devices={"CE", "CLIENT"},
        device_capabilities={
            "CLIENT": {READ_BGP_PEER_STATUS: DeviceCapabilityApplicability.UNSUPPORTED},
            "CE": {READ_BGP_PEER_STATUS: DeviceCapabilityApplicability.SUPPORTED},
        },
    )
    caps = containerlab_capabilities()
    ledger = InMemoryEvidenceLedger()
    view = initial_network_context(case_id)

    plan_client = plan_context_discovery(
        need_client, network_view=view, ledger=ledger, scope=scope, task=task,
        capabilities=caps, inventory=inventory,
    )
    assert plan_client.status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert "CAPABILITY_APPLICABILITY" in plan_client.detail
    assert "CLIENT" in plan_client.detail

    plan_ce = plan_context_discovery(
        need_ce, network_view=view, ledger=ledger, scope=scope, task=task,
        capabilities=caps, inventory=inventory,
    )
    assert plan_ce.status is DiscoveryPlanStatus.OPTIONS_AVAILABLE
    assert plan_ce.candidates[0].target_device == "CE"

    # If a device named CLIENT has UNKNOWN applicability, probing is still permitted
    unknown_inv = attested_inventory(lab_name="lab", devices={"CE", "CLIENT"})
    plan_unknown = plan_context_discovery(
        need_client, network_view=view, ledger=ledger, scope=scope, task=task,
        capabilities=caps, inventory=unknown_inv,
    )
    assert plan_unknown.status is DiscoveryPlanStatus.OPTIONS_AVAILABLE


async def test_vertical_invalid_assessment_recovers_into_host_bound_verification(
    tmp_path, fake_docker, monkeypatch
) -> None:
    """Vertical Chain 1 & 4: Invalid STRENGTHENED -> actionable feedback -> RETAINED + VERIFY -> Finding -> CONCLUDE/ABSTAIN."""
    fake_docker.configure(_local_scenario())
    environment = LabEnvironment.from_env(
        dotenv_path=_write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "state.db")
    case_id = "case:pilot-a-vertical"
    bound_goals: list[str] = []

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T]
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return schema.model_validate({
                    "scope_prior": {"observation_targets": ["CE"], "protocol_domains": ["bgp"]}
                })
            if role == "diagnosis.verifier":
                goal = payload["goal"]
                bound_goals.append(goal.goal_id)
                assert goal.case_id == case_id
                return schema.model_validate({"action": {
                    "kind": "EVALUATE",
                    "claims": [{
                        "role": "DECISIVE",
                        "relevance": "Check whether route exists.",
                        "addresses_refs": list(goal.critical_unknown_refs),
                        "claim": {
                            "predicate": "EXISTS",
                            "subject": {
                                "object_type": "BGP_ROUTE",
                                "identity": {
                                    "device": "CE",
                                    "vrf": "default",
                                    "afi_safi": "ipv4",
                                    "table": "loc_rib",
                                    "prefix": "10.10.10.10/32",
                                },
                            },
                            "scope": {"device": "CE"},
                        },
                    }],
                }})
            rev = payload["diagnosis_revision"]
            if rev == 0:
                return schema.model_validate({
                    "hypotheses": [{
                        "ref": "H1",
                        "mechanism": "Route missing on CE.",
                        "assessment": "PROPOSED",
                        "rationale": "Initial hypothesis.",
                    }],
                    "critical_unknowns": [{
                        "ref": "CU1",
                        "question": "Is 10.10.10.10/32 in CE Loc-RIB?",
                        "hypothesis_refs": ["H1"],
                        "observation_operation": "READ_BGP_ROUTE",
                    }],
                    "read_network": {
                        "device": "CE",
                        "operation": "READ_BGP_ROUTE",
                        "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
                        "args": {"prefix": "10.10.10.10/32", "semantics": "exact_prefix"},
                        "purpose": "Check CE Loc-RIB.",
                    },
                    "proposal": {
                        "case_revision": payload["decision_input"]["case_revision"],
                        "scope_revision": payload["decision_input"]["scope_revision"],
                        "evidence_version": payload["decision_input"]["evidence_version"],
                        "decision": "CONTINUE",
                        "investigation_value": "Check whether 10.10.10.10/32 is in CE Loc-RIB.",
                    },
                })
            if rev == 1:
                # Try illegal STRENGTHENED without Findings
                ev_list = payload["context_pack"].get("evidence_summary", [])
                assert ev_list, f"No evidence_summary at rev=1: {payload['context_pack'].get('read_feedback')}"
                ev_id = ev_list[0]["evidence_id"]
                return schema.model_validate({
                    "hypotheses": [{
                        "ref": "H1",
                        "mechanism": "Route missing on CE.",
                        "assessment": "STRENGTHENED",
                        "rationale": "Evidence shows route absent.",
                        "evidence_refs": [ev_id],
                    }],
                    "critical_unknowns": [],
                    "verify_hypothesis": {
                        "requested_operation": "READ_BGP_ROUTE",
                        "targets": [{
                            "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                            "table": "loc_rib", "prefix": "10.10.10.10/32",
                        }],
                        "goal": {
                            "question": "Verify 10.10.10.10/32 presence in CE Loc-RIB.",
                            "purpose": "CONFIRM_MECHANISM",
                            "hypothesis_refs": ["H1"],
                            "critical_unknown_refs": ["CU1"],
                        },
                    },
                })
            if rev == 2:
                fb = payload["admission_feedback"]
                assert fb is not None
                assert fb["code"] == "NON_TERMINAL_FINDING_REFS"
                assert fb["allowed_assessments"] == ["RETAINED"]
                ev_id = payload["context_pack"]["evidence_summary"][0]["evidence_id"]
                return schema.model_validate({
                    "hypotheses": [{
                        "ref": "H1",
                        "mechanism": "Route missing on CE.",
                        "assessment": "RETAINED",
                        "rationale": "Evidence shows route absent; verifying formally.",
                        "evidence_refs": [ev_id],
                    }],
                    "critical_unknowns": [],
                    "verify_hypothesis": {
                        "requested_operation": "READ_BGP_ROUTE",
                        "targets": [{
                            "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                            "table": "loc_rib", "prefix": "10.10.10.10/32",
                        }],
                        "goal": {
                            "question": "Verify 10.10.10.10/32 presence in CE Loc-RIB.",
                            "purpose": "CONFIRM_MECHANISM",
                            "hypothesis_refs": ["H1"],
                            "critical_unknown_refs": ["CU1"],
                        },
                    },
                })
            # rev == 3: Verifier returned Finding -> update formal assessment & abstain
            assert payload["feedback"].finding_refs, f"No findings: {payload['feedback']}"
            fid = payload["feedback"].finding_refs[0]
            return schema.model_validate({
                "hypotheses": [{
                    "ref": "H1",
                    "mechanism": "Route missing on CE.",
                    "assessment": "SUPPORTED",
                    "rationale": "Finding confirms route is absent.",
                    "finding_refs": [fid],
                }],
                "critical_unknowns": [],
                "abstain": "Route absence confirmed; upstream cause requires further evidence.",
            })

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0, model_factory=lambda _: Model(),
    ).start(
        StartDiagnosisCommand(
            case_id=case_id,
            scenario_id="pilot-a-vertical",
            question="10.10.10.10 is unreachable from CE.",
            requested_read_devices={"CE"},
        )
    )
    assert result.status is CaseStatus.ABSTAINED
    assert len(bound_goals) == 1
    assert bound_goals[0].startswith(f"goal:{case_id}:")
    assert result.context_pack is not None
    assert len(result.context_pack.finding_summary) == 1
