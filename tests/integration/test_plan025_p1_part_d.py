"""Plan 02.5-P1 Part D tests: local failure recovery, context pruning, and terminal boundary enforcement."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from gda_fixtures import validate_scripted_turn
import pytest
from test_diagnose_entry import PREFIX, scenario, write_dotenv

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import CaseStatus
from anthill.network.environment import LabEnvironment


@pytest.mark.asyncio
async def test_repeated_conclude_rejection_recovers_to_verify_formal_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_docker,
) -> None:
    """Two consecutive CONCLUDE rejections on C1_POLICY_INPUT_UNVERIFIED must not abort the Case;
    Host surfaces CONCLUDE_BLOCKED_ON_CURRENT_STATE, preserves committed state, lets GDA pivot to
    VERIFY_FORMAL (RELATION_EXISTS + POLICY_EVALUATES_TO), and completes cleanly."""
    from fixtures.config_evidence import SAMPLE_BGP_RAW

    raw = SAMPLE_BGP_RAW.decode().split("\n", 1)[1]
    peer = "192.0.2.6"
    received_json = json.dumps({
        "receivedRoutes": {
            PREFIX: [{
                "network": "10.10.10.0", "prefixLen": 24, "nextHop": peer,
                "path": [], "appliedStatusSymbols": {"*": True},
            }],
        },
        "totalPrefixCounter": 1,
        "filteredPrefixCounter": 0,
    })
    fake_docker.configure(scenario(present=True) | {"exec": {"stdout": received_json}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "partd-recover.sqlite")
    case_id = "case:partd:recover"

    conclude_attempts = 0
    verifier_round = 0
    saw_pruned_audits = False
    saw_conclude_blocked = False

    class Model:
        def remaining_calls(self) -> int:
            return 20

        async def propose(self, role: str, instructions: str, payload: object, schema: type[Any]) -> Any:
            nonlocal conclude_attempts, verifier_round, saw_pruned_audits, saw_conclude_blocked
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.verifier":
                verifier_round += 1
                if any("pre_policy" in str(t) for t in payload["exact_targets"]):
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "EVALUATE",
                        "claims": [{
                            "role": "DECISIVE", "relevance": "Check pre-policy route receipt.",
                            "addresses_refs": ["Q-R"],
                            "claim": {
                                "predicate": "EXISTS",
                                "subject": {
                                    "object_type": "BGP_ROUTE",
                                    "identity": {
                                        "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                                        "peer": peer, "table": "adj_rib_in_pre_policy", "prefix": PREFIX,
                                    },
                                },
                                "scope": {"device": "CE"},
                                "args": {"selection": "any"},
                            },
                        }],
                    }})
                if (
                    payload.get("binding_discovery")
                    and payload["progress"].rounds == 1
                    and not any(e.fact.get("kind") == "peer_policy_binding" for e in payload["progress"].observed_evidence)
                ):
                    return validate_scripted_turn(schema, payload, {
                        "action": {"kind": "DISCOVER_BINDING", "token": next(iter(payload["binding_discovery"]))},
                    })
                q_addr = "Q-B" if "Q-B" in payload["allowed_addresses_refs"] else "Q-P"
                policy_claim = {
                    "role": "DECISIVE", "relevance": "Evaluate effective import policy action.",
                    "addresses_refs": [q_addr],
                    "claim": {
                        "predicate": "POLICY_EVALUATES_TO",
                        "subject": {
                            "object_type": "ROUTING_POLICY",
                            "identity": {
                                "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                                "stage": "bgp_import", "policy_name": "FROM-ISP",
                            },
                        },
                        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4"},
                        "args": {"policy_name": "FROM-ISP", "input_prefix": PREFIX},
                    },
                }
                relation_claim = {
                    "role": "DECISIVE", "relevance": "Verify explicit peer-policy binding.",
                    "addresses_refs": [q_addr],
                    "claim": {
                        "predicate": "RELATION_EXISTS",
                        "subject": {
                            "object_type": "BGP_PEER",
                            "identity": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer},
                        },
                        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4"},
                        "args": {
                            "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
                            "policy": {
                                "object_type": "ROUTING_POLICY",
                                "identity": {
                                    "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                                    "stage": "bgp_import", "policy_name": "FROM-ISP",
                                },
                            },
                        },
                    },
                }
                # First verification of policy omits RELATION_EXISTS -> triggers C1_POLICY_INPUT_UNVERIFIED at CONCLUDE.
                # Second verification submits both -> enables completion.
                claims = [policy_claim] if verifier_round <= 3 else [policy_claim, relation_claim]
                return validate_scripted_turn(schema, payload, {"action": {"kind": "EVALUATE", "claims": claims}})

            # diagnosis.general
            rev = payload["diagnosis_revision"]
            ctx = ContextPack.model_validate(payload["context_pack"])
            raw_ep = payload["context_pack"].get("epistemic_state", {})
            if raw_ep.get("hypotheses"):
                assert "audits" not in raw_ep["hypotheses"][0]
                assert "revisions" not in raw_ep["hypotheses"][0]
                saw_pruned_audits = True
            d = payload["decision_input"]
            base = {k: d[k] for k in ("case_revision", "scope_revision", "evidence_version")}
            hyp = {
                "ref": "H1",
                "mechanism": "CE inbound FROM-ISP seq 5 denies 10.10.10.0/24.",
                "rationale": "Verify input route and import policy evaluation.",
                "fault_targets": ["CE"],
            }
            if rev == 0:
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [hyp],
                    "critical_unknowns": [{"ref": "Q-R", "question": "Does CE receive 10.10.10.0/24 pre-policy?", "hypothesis_refs": ["H1"]}],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_BGP_ROUTE",
                        "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer, "table": "adj_rib_in_pre_policy", "prefix": PREFIX}],
                        "question": "Does CE receive 10.10.10.0/24 pre-policy?",
                        "purpose": "DISCOVER_DEPENDENCY",
                        "hypothesis_refs": ["H1"],
                        "critical_unknown_refs": ["Q-R"],
                    },
                })
            if rev == 1:
                fake_docker.configure(scenario(present=True) | {"exec": {"stdout": raw}})
                r_finding = ctx.finding_summary[0].finding.finding_id
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{**hyp, "finding_refs": [r_finding]}],
                    "critical_unknowns": [{"ref": "Q-P", "question": "What is FROM-ISP action on 10.10.10.0/24?", "hypothesis_refs": ["H1"]}],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_DEVICE_CONFIG",
                        "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer, "stage": "bgp_import", "prefix": PREFIX}],
                        "question": "What is FROM-ISP action on 10.10.10.0/24?",
                        "purpose": "DISCOVER_DEPENDENCY",
                        "hypothesis_refs": ["H1"],
                        "critical_unknown_refs": ["Q-P"],
                        "route_input_finding_ref": r_finding,
                    },
                })
            fb = payload.get("admission_feedback") or {}
            drow = payload["context_pack"].get("question_result")
            q_disp = (
                [{
                    "question_ref": drow["link"]["question_ref"],
                    "outcome": "ANSWERED" if drow.get("finding_refs") else "NO_CHANGE",
                    "answer": "Recorded partial verification.",
                    "reason": "Acknowledge verification result before follow-up.",
                    "basis_refs": drow.get("finding_refs", []),
                }]
                if drow and drow.get("requires_disposition")
                else []
            )
            if isinstance(fb, dict) and fb.get("action_outcome") == "CONCLUDE_BLOCKED_ON_CURRENT_STATE":
                saw_conclude_blocked = True
                r_finding = next(
                    row.finding.finding_id for row in ctx.finding_summary
                    if row.claim.predicate.value == "EXISTS"
                )
                return validate_scripted_turn(schema, payload, {
                    "critical_unknowns": [{"ref": "Q-B", "question": "Confirm FROM-ISP binding and action on CE peer 192.0.2.6.", "hypothesis_refs": ["H1"]}],
                    **({"question_dispositions": q_disp} if q_disp else {}),
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_DEVICE_CONFIG",
                        "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer, "stage": "bgp_import", "prefix": PREFIX}],
                        "question": "Confirm FROM-ISP binding and action on CE peer 192.0.2.6.",
                        "purpose": "RESOLVE_CAUSAL_LINK",
                        "hypothesis_refs": ["H1"],
                        "critical_unknown_refs": ["Q-B"],
                        "route_input_finding_ref": r_finding,
                    },
                })
            conclude_attempts += 1
            all_findings = [row.finding.finding_id for row in ctx.finding_summary]
            cfg = next(
                row for row in ctx.evidence_summary
                if row.fact.get("kind") == "route_map_sequence" and row.fact.get("sequence") == 5
            )
            return validate_scripted_turn(schema, payload, {
                "hypotheses": [{
                    **hyp,
                    "finding_refs": all_findings,
                    "explanation_status": "ADEQUATE",
                    "most_specific_localization": "CE inbound FROM-ISP seq 5",
                }],
                "question_dispositions": [
                    {
                        "question_ref": q.ref, "outcome": "ANSWERED",
                        "answer": f"Resolved via formal findings ({conclude_attempts}).",
                        "reason": "Formally verified.", "basis_refs": all_findings,
                    }
                    for q in ctx.epistemic_state.critical_unknowns
                    if q.disposition == "OPEN"
                ],
                "action": {
                    **base,
                    "kind": "CONCLUDE",
                    "selected_hypotheses": ["H1"],
                    "explained_symptoms": [s.symptom_id for s in ctx.diagnosis_goal.symptoms],
                    "causal_adequacy": {"finding_refs": all_findings, "rationale": "Pre-policy route denied by bound seq 5."},
                    "anchors": [{
                        "hypothesis_ref": "H1",
                        "kind": "CONFIGURATION",
                        "device": "CE",
                        "subject_key": cfg.subject_key,
                        "evidence_ref": cfg.evidence_id,
                        "finding_refs": all_findings,
                        "contribution": "Bound import rule FROM-ISP seq 5 denies 10.10.10.0/24.",
                    }],
                },
            })

    outcome = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        discovery_reads=0,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="partd:recover",
        question=f"Destination {PREFIX} is unreachable from CE.",
        requested_read_devices={"CE"},
    ))
    assert outcome.status is CaseStatus.COMPLETED
    assert conclude_attempts == 3
    assert saw_conclude_blocked
    assert saw_pruned_audits
    recovered = recover_diagnosis_trace(store, case_id)
    assert recovered["hypothesis_state"] is not None


@pytest.mark.asyncio
async def test_third_identical_conclude_failure_and_security_errors_stay_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_docker,
) -> None:
    """Repeating CONCLUDE a 3rd time with the same failure still hits DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED,
    and authorization violations on READ_NETWORK never grant unauthorized reads."""
    received_json = json.dumps({
        "receivedRoutes": {
            PREFIX: [{
                "network": "10.10.10.0", "prefixLen": 24, "nextHop": "192.0.2.6",
                "path": [], "appliedStatusSymbols": {"*": True},
            }],
        },
        "totalPrefixCounter": 1,
        "filteredPrefixCounter": 0,
    })
    fake_docker.configure(scenario(present=True) | {"exec": {"stdout": received_json}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "partd-terminal.sqlite")
    case_id = "case:partd:terminal"
    step = 0
    conclude_repeats = 0

    class Model:
        def remaining_calls(self) -> int:
            return 20 - step

        async def propose(self, role: str, instructions: str, payload: object, schema: type[Any]) -> Any:
            nonlocal step, conclude_repeats
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.verifier":
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "EVALUATE",
                    "claims": [{
                        "role": "DECISIVE", "relevance": "Check pre-policy route.",
                        "addresses_refs": ["Q-R"],
                        "claim": {
                            "predicate": "EXISTS",
                            "subject": {
                                "object_type": "BGP_ROUTE",
                                "identity": {
                                    "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                                    "peer": "192.0.2.6", "table": "adj_rib_in_pre_policy", "prefix": PREFIX,
                                },
                            },
                            "scope": {"device": "CE"},
                            "args": {"selection": "any"},
                        },
                    }],
                }})
            d = payload["decision_input"]
            ctx = ContextPack.model_validate(payload["context_pack"])
            step += 1
            if step == 1:
                # Denied read must return READ_NOT_AUTHORIZED and never hit docker.
                return validate_scripted_turn(schema, payload, {
                    "action": {
                        "kind": "READ_NETWORK",
                        "request": {
                            "device": "ISP", "operation": "READ_BGP_PEER",
                            "scope": {"vrf": "default", "afi_safi": "ipv4"},
                            "args": {"peer": "192.0.2.5"}, "purpose": "Attempt unauthorized device read.",
                        },
                    },
                })
            if step == 2:
                assert payload["admission_feedback"]["code"] == "READ_NOT_AUTHORIZED"
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{"ref": "H1", "mechanism": "Route denied.", "rationale": "Check route.", "fault_targets": ["CE"]}],
                    "critical_unknowns": [{"ref": "Q-R", "question": "Does CE receive 10.10.10.0/24 pre-policy?", "hypothesis_refs": ["H1"]}],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_BGP_ROUTE",
                        "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.6", "table": "adj_rib_in_pre_policy", "prefix": PREFIX}],
                        "question": "Does CE receive 10.10.10.0/24 pre-policy?",
                        "purpose": "DISCOVER_DEPENDENCY",
                        "hypothesis_refs": ["H1"],
                        "critical_unknown_refs": ["Q-R"],
                    },
                })
            conclude_repeats += 1
            if conclude_repeats == 3:
                assert payload["admission_feedback"]["action_outcome"] == "CONCLUDE_BLOCKED_ON_CURRENT_STATE"
            f_ref = ctx.finding_summary[0].finding.finding_id
            return validate_scripted_turn(schema, payload, {
                "hypotheses": [{
                    "ref": "H1", "mechanism": "Route denied.", "rationale": "Bad anchor test.",
                    "fault_targets": ["CE"], "finding_refs": [f_ref],
                    "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer",
                }],
                "question_dispositions": [
                    {
                        "question_ref": q.ref, "outcome": "ANSWERED",
                        "answer": "Verified.", "reason": "Finding delivered.", "basis_refs": [f_ref],
                    }
                    for q in ctx.epistemic_state.critical_unknowns
                    if q.disposition == "OPEN"
                ],
                "action": {
                    **{k: d[k] for k in ("case_revision", "scope_revision", "evidence_version")},
                    "kind": "CONCLUDE",
                    "selected_hypotheses": ["H1"],
                    "explained_symptoms": [s.symptom_id for s in ctx.diagnosis_goal.symptoms],
                    "causal_adequacy": {"finding_refs": [f_ref], "rationale": "Test repeated CONCLUDE admission stop."},
                    "anchors": [{
                        "hypothesis_ref": "H1",
                        "kind": "NON_CONFIGURATION",
                        "device": "CE",
                        "subject_key": "CE.bad",
                        "evidence_ref": "ev:missing",
                        "finding_refs": [f_ref],
                        "contribution": "Unresolved invalid evidence ref.",
                    }],
                },
            })

    outcome = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        host_policy=HostPolicy(readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"}),
        discovery_reads=0,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="partd:terminal",
        question=f"Destination {PREFIX} is unreachable from CE.",
        requested_read_devices={"CE"},
    ))
    assert outcome.status is CaseStatus.ABSTAINED
    assert conclude_repeats == 3
    assert outcome.diagnosis_trace[-1]["payload"]["stop_code"] == "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
    assert not any("isp" in " ".join(args) for args in fake_docker.calls())
