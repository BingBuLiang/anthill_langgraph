"""Plan 02.5-P1 Part C tests: deterministic policy evaluation vs explicit assertion + causal witness obligations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from gda_fixtures import validate_scripted_turn
import pytest
from test_diagnose_entry import PREFIX, scenario, write_dotenv

from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import CaseStatus, TruthValue
from anthill.network.environment import LabEnvironment


@pytest.mark.asyncio
async def test_policy_evaluation_without_expected_action_and_inverse_assertion_stays_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_docker,
) -> None:
    """Verify: (1) omitting expected_action evaluates action & sequence with TRUE finding and enables formal closure;
    (2) supplying expected_action='PERMIT' when actual is DENY keeps assertion_truth=FALSE (no inversion) and cannot ground CONCLUDE;
    (3) omitting RELATION_EXISTS blocks CONCLUDE with C1_POLICY_INPUT_UNVERIFIED."""
    from fixtures.config_evidence import SAMPLE_BGP_RAW

    raw = SAMPLE_BGP_RAW.decode().split("\n", 1)[1]
    peer = "192.0.2.6"
    received_json = json.dumps({
        "receivedRoutes": {
            PREFIX: [{
                "network": "10.10.10.0",
                "prefixLen": 24,
                "nextHop": peer,
                "path": [],
                "appliedStatusSymbols": {"*": True},
            }],
        },
        "totalPrefixCounter": 1,
        "filteredPrefixCounter": 0,
    })

    async def run_case(*, tag: str, mode: str) -> Any:
        case_dir = tmp_path / tag
        case_dir.mkdir()
        fake_docker.configure(scenario(present=True) | {"exec": {"stdout": received_json}})
        environment = LabEnvironment.from_env(
            dotenv_path=write_dotenv(case_dir, monkeypatch, fake_docker.binary),
        )
        store = SQLiteDomainStore(case_dir / "partc.sqlite")
        case_id = f"case:partc:{tag}"

        class Model:
            async def propose(self, role: str, instructions: str, payload: object, schema: type[Any]) -> Any:
                assert isinstance(payload, dict)
                if role == "diagnosis.scoping":
                    return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
                if role == "diagnosis.verifier":
                    if any("pre_policy" in str(t) for t in payload["exact_targets"]):
                        return validate_scripted_turn(schema, payload, {"action": {
                            "kind": "EVALUATE",
                            "claims": [{
                                "role": "DECISIVE",
                                "relevance": "Check pre-policy receipt.",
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
                    if payload.get("binding_discovery") and payload["progress"].rounds == 1:
                        return validate_scripted_turn(schema, payload, {
                            "action": {"kind": "DISCOVER_BINDING", "token": next(iter(payload["binding_discovery"]))},
                        })
                    policy_claim: dict[str, Any] = {
                        "role": "DECISIVE",
                        "relevance": "Evaluate effective policy action on observed input.",
                        "addresses_refs": ["Q-P"],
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
                    if mode == "false-assertion":
                        policy_claim["claim"]["args"]["expected_action"] = "PERMIT"
                    claims = [policy_claim]
                    if mode != "missing-binding":
                        claims.append({
                            "role": "DECISIVE",
                            "relevance": "Verify peer-policy binding.",
                            "addresses_refs": ["Q-P"],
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
                        })
                    return validate_scripted_turn(schema, payload, {"action": {"kind": "EVALUATE", "claims": claims}})

                rev = payload["diagnosis_revision"]
                ctx = ContextPack.model_validate(payload["context_pack"])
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
                        "critical_unknowns": [{"ref": "Q-P", "question": "What is the effective action of FROM-ISP on 10.10.10.0/24?", "hypothesis_refs": ["H1"]}],
                        "action": {
                            "kind": "VERIFY_FORMAL",
                            "requested_operation": "READ_DEVICE_CONFIG",
                            "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer, "stage": "bgp_import", "prefix": PREFIX}],
                            "question": "What is the effective action of FROM-ISP on 10.10.10.0/24?",
                            "purpose": "DISCOVER_DEPENDENCY",
                            "hypothesis_refs": ["H1"],
                            "critical_unknown_refs": ["Q-P"],
                            "route_input_finding_ref": r_finding,
                        },
                    })
                if payload.get("admission_feedback"):
                    return validate_scripted_turn(schema, payload, {
                        "action": {"kind": "ABSTAIN", "reason": f"Rejected: {payload['admission_feedback']['code']}"},
                    })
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
                            "question_ref": q.ref,
                            "outcome": "ANSWERED",
                            "answer": "Verified via formal inspection.",
                            "reason": "Formally resolved by delivered findings.",
                            "basis_refs": all_findings,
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

        return await VerificationCaseApplication(
            environment=environment, domain_store=store, model_factory=lambda _: Model(),
            discovery_reads=0,
        ).start(StartDiagnosisCommand(
            case_id=case_id, scenario_id=f"partc:{tag}",
            question=f"Destination {PREFIX} is unreachable from CE.",
            requested_read_devices={"CE"},
        ))

    eval_outcome = await run_case(tag="eval-ok", mode="evaluate")
    assert eval_outcome.status is CaseStatus.COMPLETED
    assert eval_outcome.diagnosis_result is not None

    false_outcome = await run_case(tag="false-assert", mode="false-assertion")
    assert false_outcome.status is CaseStatus.ABSTAINED
    assert any(
        e["kind"] == "diagnosis_correction" and "C1_POLICY_INPUT_UNVERIFIED" in str(e["payload"])
        for e in false_outcome.diagnosis_trace
    )
    # Assert no truth inversion occurred on the PERMIT assertion!
    assert any(
        d["claim"]["args"].get("expected_action") == "PERMIT"
        and d["assertion_truth"] == TruthValue.FALSE.value
        and d["policy_action"] == "DENY"
        for d in false_outcome.partial_diagnosis["verified_claim_details"]
    )

    no_bind_outcome = await run_case(tag="no-bind", mode="missing-binding")
    assert no_bind_outcome.status is CaseStatus.ABSTAINED
    assert any(
        e["kind"] == "diagnosis_correction" and "C1_POLICY_INPUT_UNVERIFIED" in str(e["payload"])
        for e in no_bind_outcome.diagnosis_trace
    )
