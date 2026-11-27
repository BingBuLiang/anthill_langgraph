"""Application tests with a scripted model and local transport fixtures."""

import json

import pytest
from test_p4_a_1_vertical_slices import _app
from test_p4_a_2_vertical_slices import (
    CE_MTU,
    ISP_MTU,
    WITNESS,
    Investigation,
    cli,
    event_rows,
    inspect,
    ref,
    retain,
    run,
    seen_observation,
)

from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.goals import AssessmentTier, CausalScope, VerificationReport

FACT_SCOPE = "Current CE eth0 operational interface"
CAUSAL_SCOPE = "Current CE–ISP eth0 OSPF adjacency"
ACTUAL = "The MTU check contributed to the CE–ISP eth0 adjacency failure."
SOLE = "The MTU check was the sole cause of the CE–ISP eth0 adjacency failure."
RELATION = "The interfaces belong to the same target adjacency."
CONDITION = "CE enforced the MTU check on DBD reception."
RIVAL = "Packet loss may coexist with the observed local mechanism."


class ScopedInvestigation(Investigation):
    tier: AssessmentTier = 1
    assessment_scope = FACT_SCOPE
    causal_scope: CausalScope | None = None
    assessment_conjuncts: tuple[str, ...] = ()
    echo: str | None = None

    def general(self, payload):
        turn = super().general(payload)
        if "verify_hypothesis" in turn:
            turn["verify_hypothesis"]["goal"].update(
                assessment_tier=self.tier,
                assessment_scope=self.assessment_scope,
                causal_scope=self.causal_scope,
                assessment_conjuncts=self.assessment_conjuncts,
            )
            for hypothesis in turn["hypotheses"]:
                hypothesis["most_specific_localization"] = self.assessment_scope
        elif self.echo and self.gda_calls == 2:
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            assert hypothesis["evidence_assessment"] == "SUPPORTED"
            assert isinstance(self.gda_report, VerificationReport)
            assert self.gda_report.agent_assessment is not None
            assert self.gda_report.agent_assessment.status == "SUPPORTED"
            turn["hypotheses"] = [
                {
                    key: hypothesis[key]
                    for key in (
                        "ref",
                        "mechanism",
                        "assessment",
                        "evidence_assessment",
                        "assessment_basis_refs",
                        "most_specific_localization",
                        "fault_targets",
                        "rationale",
                    )
                }
            ]
            if self.echo == "forge":
                turn["hypotheses"][0]["evidence_assessment"] = "REFUTED"
            if self.echo == "cross-goal":
                turn["hypotheses"][0]["mechanism"] = "The entire business failure is explained."
        return turn


def fact(statement, **fields):
    return {
        "statement": statement,
        "tier": 1,
        "conclusion_scope": FACT_SCOPE,
        "assessment": "UNRESOLVED",
        "explanation": "Bind the exact field to CE eth0.",
        **fields,
    }


def discriminative_read(payload, statement, *, action=None, kind="READ_CLI", witness=False):
    premise_id = ref(payload, statement)
    assert premise_id in payload["progress"].investigation.gap_refs
    return {"action": {
        "kind": kind,
        "request": action if action is not None else cli(),
        "investigation_refs": [premise_id],
        "material_gap": "Current retained material does not cover the assigned premise.",
        "expected_outcomes": [
            {
                "observation": "Target DBD MTU rejection is recorded" if witness
                else "Exact target value in the requested view matches the premise",
                "impact": "Supports this scoped premise",
            },
            {
                "observation": "Target DBD is accepted under the MTU check" if witness
                else "Exact target value in the requested view differs",
                "impact": "Challenges this scoped premise if coverage matches",
            },
        ],
    }}


def fact_steps(statement, judgment):
    def assess(payload, _):
        assert '"mtu": 1500' in payload["evidence_access_feedback"]["retained_text"]
        assert payload["progress"].agent_assessment.status == "UNDETERMINED"
        return {"action": {
            "kind": "EVALUATE",
            "assessments": [
                fact(
                    statement,
                    assessment=judgment,
                    span_refs=[payload["evidence_access_feedback"]["span"]["span_id"]],
                    coverage_explanation="The explicit MTU value is present on CE eth0.",
                )
            ]
        }}

    def stop(payload, _):
        assert payload["progress"].agent_assessment.status == judgment
        return {"action": {"kind": "STOP", "reason": "The current scope has been evaluated."}}

    return [
        {"action": {"kind": "EVALUATE", "assessments": [fact(statement)]}},
        lambda p, _: discriminative_read(p, statement),
        lambda p, _: {
            "action": {"kind": "INSPECT_EVIDENCE", "request": inspect(seen_observation(p, "CE"))}
        },
        lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
        assess,
        stop,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("echo", ["exact", "forge", "cross-goal"])
async def test_tier_one_without_checker_and_hypothesis_projection(tmp_path, echo):
    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED"), targets=[{"device": "CE"}], question=CE_MTU
    )
    model.echo = echo
    result, report, store = await run(tmp_path, model)
    aggregate = report["agent_assessment"]
    assert aggregate["status"] == "SUPPORTED"
    assert aggregate["formal_status"] == "UNKNOWN"
    assert len(aggregate["basis_assessment_refs"]) == 1
    assert report["status"] == "UNRESOLVED"
    assert not report["finding_refs"]
    assert result.partial_diagnosis is not None
    assert not result.partial_diagnosis["verified_claims"]
    assert result.context_pack is not None
    assert result.context_pack.epistemic_state.hypotheses[0].evidence_assessment == "SUPPORTED"
    corrections = event_rows(result, "diagnosis_correction")
    unauthorized = [
        row for row in corrections if "UNAUTHORIZED_EVIDENCE_ASSESSMENT" in str(row)
    ]
    assert bool(unauthorized) == (echo != "exact")
    with store.transaction(write=False) as tx:
        assert not tx.findings(result.case_id)


@pytest.mark.asyncio
async def test_direct_target_refutation_has_no_formal_false(tmp_path):
    statement = "The CE interface eth0 reports MTU 9000."
    other = "The CE interface eth0 participates in OSPF."
    model = ScopedInvestigation(
        fact_steps(statement, "REFUTED"),
        targets=[{"device": "CE"}],
        question=f"{statement} AND {other}",
    )
    model.assessment_conjuncts = (statement, other)
    _, report, _ = await run(tmp_path, model)
    assert report["agent_assessment"]["status"] == "REFUTED"
    assert report["agent_assessment"]["formal_status"] == "UNKNOWN"
    assert not report["finding_refs"]


# These are synthetic observations, including the DBD event. No FRR event was captured here.
CONDITION_FIXTURE = json.dumps(
    {
        "fixture": "synthetic P4-A.3",
        "interface": "eth0",
        "mtu": 1500,
        "target_neighbor": "ISP.eth0",
        "dbd_receive_mtu_check": "enabled",
        "event_id": "synthetic-dbd-1",
        "independent_packet_loss": "recorded",
    }
)
EVENT_FIXTURE = json.dumps(
    {
        "fixture": "synthetic P4-A.3",
        "event_id": "synthetic-dbd-1",
        "event": "DBD_REJECT_MTU",
        "direction": "ISP.eth0 -> CE.eth0",
        "advertised_mtu": 9000,
        "receiver_mtu": 1500,
        "neighbor_transition": "ExStart -> ExStart",
    }
)


def synthetic_docker(script):
    return script.replace(
        "sys.stdout.write(CE_IF)",
        f"sys.stdout.write({EVENT_FIXTURE!r} if args[1] == 'f' * 64 else {CONDITION_FIXTURE!r})",
    )


def causal_steps(scope):
    def item(statement, role="FACTUAL", **fields):
        return {
            "statement": statement,
            "premise_role": role,
            "tier": 3,
            "conclusion_scope": CAUSAL_SCOPE,
            "causal_scope": scope,
            "assessment": "UNRESOLVED",
            "explanation": "Use the stipulated synthetic field data.",
            **fields,
        }

    def premises(payload, _):
        window = payload["evidence_access_feedback"]
        assert "synthetic P4-A.3" in window["retained_text"]
        span = window["span"]["span_id"]
        supported = {"assessment": "SUPPORTED", "span_refs": [span]}
        return {"action": {
            "kind": "EVALUATE",
            "assessments": [
                item(CE_MTU, **supported),
                item(RELATION, "STRUCTURAL", **supported),
                item(
                    CONDITION,
                    "MECHANISM_CONDITION",
                    necessity="SUFFICIENT_BRANCH",
                    alternative_group="mtu",
                    **supported,
                ),
                item(
                    "A router ID collision caused the DBD to fail.",
                    "MECHANISM_CONDITION",
                    necessity="SUFFICIENT_BRANCH",
                    alternative_group="router-id",
                ),
                item(
                    RIVAL,
                    "RIVAL_EXPLANATION",
                    necessity="AUXILIARY",
                    rival_relation="CO_CONTRIBUTOR",
                    rival_disposition="MAY_COEXIST",
                    span_refs=[span],
                    coverage_explanation="Independent loss can coexist with DBD rejection.",
                ),
            ]
        }}

    def witness(payload, _):
        window = payload["evidence_access_feedback"]
        assert "DBD_REJECT_MTU" in window["retained_text"]
        assert payload["progress"].agent_assessment.status == "PROVISIONAL"
        return {"action": {
            "kind": "EVALUATE",
            "assessments": [
                item(ISP_MTU, assessment="SUPPORTED", span_refs=[window["span"]["span_id"]]),
                item(
                    WITNESS,
                    "MECHANISM_WITNESS",
                    assessment="SUPPORTED",
                    witness_kind="EVENT",
                    necessity="SUFFICIENT_BRANCH",
                    alternative_group="mtu",
                    span_refs=[window["span"]["span_id"]],
                    requires_premise_refs=[ref(payload, RELATION), ref(payload, CONDITION)],
                    coverage_explanation="The event ID, direction and MTUs match the target DBD.",
                ),
            ]
        }}

    steps = [
        {"action": {"kind": "EVALUATE", "assessments": [item(CE_MTU)]}},
        lambda p, _: discriminative_read(p, CE_MTU),
        lambda p, _: {
            "action": {"kind": "INSPECT_EVIDENCE", "request": inspect(seen_observation(p, "CE"))}
        },
        lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
        premises,
        lambda p, _: {
            "action": {
                "kind": "EVALUATE",
                "assessments": [
                    item(
                        WITNESS,
                        "MECHANISM_WITNESS",
                        necessity="SUFFICIENT_BRANCH",
                        alternative_group="mtu",
                        requires_premise_refs=[ref(p, RELATION), ref(p, CONDITION)],
                    )
                ],
            }
        },
        lambda p, _: discriminative_read(p, WITNESS, action=cli("ISP"), witness=True),
        lambda p, _: {
            "action": {"kind": "INSPECT_EVIDENCE", "request": inspect(seen_observation(p, "ISP"))}
        },
        lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
        witness,
    ]
    return steps


@pytest.mark.asyncio
async def test_synthetic_actual_contribution_and_linked_scope_narrowing(tmp_path):
    class Narrowing(ScopedInvestigation):
        tier = 3
        assessment_scope = CAUSAL_SCOPE
        causal_scope = "SOLE_CAUSE"

        def general(self, payload):
            if self.gda_calls == 1:
                strong_report = payload["feedback"]
                assert strong_report.agent_assessment.status == "PROVISIONAL"
                self.gda_calls += 1
                return {
                    "hypotheses": [],
                    "critical_unknowns": [],
                    "verify_hypothesis": {
                        "goal": {
                            "question": ACTUAL,
                            "hypothesis_refs": ["h1"],
                            "assessment_tier": 3,
                            "assessment_scope": CAUSAL_SCOPE,
                            "causal_scope": "ACTUAL_FAULT_CONTRIBUTION",
                            "parent_goal_ref": strong_report.goal_id,
                        },
                        "targets": self.targets,
                    },
                }
            return super().general(payload)

    model = Narrowing(
        causal_steps("SOLE_CAUSE") + causal_steps("ACTUAL_FAULT_CONTRIBUTION"),
        question=SOLE,
        targets=[{"device": "CE"}, {"device": "ISP"}],
    )
    app, store = _app(tmp_path, model, quota_overrides={BudgetResource.LLM_CALL: 28})
    fake = tmp_path / "fake_docker_p4a1.py"
    fake.write_text(synthetic_docker(fake.read_text()))
    result = await app.start(
        StartDiagnosisCommand(
            case_id="case:p4a3",
            scenario_id="scenario:p4a3",
            question=SOLE,
            requested_read_devices={"CE", "ISP"},
        )
    )
    strong, weak = event_rows(result, "verification_report")
    assert result.status is CaseStatus.ABSTAINED
    assert result.partial_diagnosis is not None
    assert not result.partial_diagnosis["verified_claims"]
    assert strong["agent_assessment"]["status"] == "PROVISIONAL"
    assert "EXCLUSIVITY_NOT_ESTABLISHED" in strong["agent_assessment"]["reason_codes"]
    assert strong["investigation"]["assessment_stop"] == {
        "kind": "EPISTEMIC", "reason_code": "EXCLUSIVITY_NOT_ESTABLISHED",
    }
    assert weak["investigation"]["assessment_stop"]["kind"] == "SUFFICIENT"
    aggregate = weak["agent_assessment"]
    assert aggregate["status"] == "SUPPORTED"
    assert aggregate["parent_goal_ref"] == strong["goal_id"]
    assert aggregate["goal_id"] != strong["goal_id"]
    assert aggregate["formal_status"] == "UNKNOWN"
    assert len(aggregate["witness_refs"]) == 1
    assert aggregate["selected_branch"] == "mtu"
    assert aggregate["branch_states"] == {"mtu": "SUPPORTED", "router-id": "UNRESOLVED"}
    assert set(aggregate["rival_status"].values()) == {"MAY_COEXIST"}
    assert strong["status"] == weak["status"] == "UNRESOLVED"
    with store.transaction(write=False) as tx:
        assert not tx.findings(result.case_id)


@pytest.mark.asyncio
async def test_completed_assignment_rechecks_freshness_without_rewriting_history(
    tmp_path, monkeypatch
):
    from datetime import timedelta

    from anthill.case.orchestration.verification_host import VerificationHost

    received = []
    original = VerificationHost.receive_report

    def capture(host, report):
        result = original(host, report)
        received.append((host, host._assignments[report.assignment_ref]))
        return result

    monkeypatch.setattr(VerificationHost, "receive_report", capture)
    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED"),
        targets=[{"device": "CE"}],
        question=CE_MTU,
    )
    _, report, _ = await run(tmp_path, model)
    [(host, grant)] = received
    assert grant.budget.lease_ref not in host.budget.reservations
    assert host.aggregate(grant).status == "SUPPORTED"
    assert host.assessments(grant)
    now = host.now()
    host.now = lambda: now + timedelta(days=1)
    stale = host.aggregate(grant)
    assert stale.status == "UNDETERMINED"
    assert "OBSERVATION_OUTSIDE_FRESHNESS_WINDOW" in str(stale.excluded_assessments)
    assert host.reports[grant.assignment_ref].agent_assessment.status == "SUPPORTED"
    assert report["accepted_assessments"] == [
        row.model_dump(mode="json") for row in host.assessments(grant)
    ]


@pytest.mark.asyncio
async def test_exact_local_finding_conflict_and_later_invalidation(tmp_path, monkeypatch):
    from test_p4_a_2_vertical_slices import ROUTE

    from anthill.case.orchestration.verification_host import VerificationHost

    statement = "The exact CE Loc-RIB route exists."
    atom = {
        "predicate": "EXISTS",
        "subject": {"object_type": "BGP_ROUTE", "identity": ROUTE},
        "scope": {"device": "CE"},
    }

    class Mixed(ScopedInvestigation):
        tier = 3
        causal_scope = "ACTUAL_FAULT_CONTRIBUTION"
        assessment_scope = "CE Loc-RIB and scoped reachability"

    def premise(**fields):
        return {
            "statement": statement,
            "tier": 3,
            "causal_scope": Mixed.causal_scope,
            "conclusion_scope": Mixed.assessment_scope,
            "assessment": "UNRESOLVED",
            "explanation": "Evaluate local route presence in the correct table.",
            **fields,
        }

    def adjudicate(payload, _):
        [finding] = payload["progress"].findings
        [requirement] = payload["progress"].requirements
        # The scripted Agent deliberately misinterprets a valid normalized route entry.
        return {"action": {
            "kind": "EVALUATE",
            "assessments": [
                premise(
                    assessment="REFUTED",
                    finding_claim=requirement["claim"],
                    evidence_refs=list(finding.evidence_refs),
                    coverage_explanation="The Agent claims the entry is absent from this view.",
                )
            ]
        }}

    hosts = []
    original = VerificationHost.receive_report

    def capture(host, report):
        result = original(host, report)
        hosts.append((host, host._assignments[report.assignment_ref]))
        return result

    monkeypatch.setattr(VerificationHost, "receive_report", capture)
    model = Mixed(
        [
            {"action": {"kind": "EVALUATE", "assessments": [premise()]}},
            lambda p, _: discriminative_read(
                p,
                statement,
                kind="READ_NETWORK",
                action={
                    "device": "CE",
                    "operation": "READ_BGP_ROUTE",
                    "scope": {key: ROUTE[key] for key in ("vrf", "afi_safi", "table")},
                    "args": {"prefix": ROUTE["prefix"]},
                    "purpose": "Observe the exact route",
                },
            ),
            {
                "action": {
                    "kind": "EVALUATE",
                    "claims": [{"claim": atom, "role": "AUXILIARY", "relevance": statement}],
                }
            },
            adjudicate,
            {
                "action": {
                    "kind": "STOP",
                    "reason": "Preserve the scoped conflict and the independent Finding.",
                }
            },
        ],
        targets=[ROUTE],
        question="The CE route state contributed to the reachability issue.",
    )
    result, report, store = await run(tmp_path, model)
    [finding_ref] = report["current_finding_refs"]
    aggregate = report["agent_assessment"]
    assert aggregate["status"] == "UNDETERMINED"
    assert aggregate["formal_basis"] == {finding_ref: "TRUE"}
    assert list(aggregate["conflict_reasons"].values()) == [["EXACT_FORMAL_FINDING_CONFLICT"]]
    assert report["status"] == "PARTIALLY_ANSWERED"
    [(host, grant)] = hosts
    finding = host.runtime.committed_finding(finding_ref)
    assert finding is not None
    for ref_id in finding.evidence_refs:
        host.runtime.ledger.mark_invalid(ref_id, "Fixture supersedes the original observation.")
    changed = host.aggregate(grant)
    assert not changed.formal_basis
    assert not changed.current_conflict_refs
    assert changed.status == "UNDETERMINED"
    with store.transaction(write=False) as tx:
        assert [row.finding_id for row in tx.findings(result.case_id)] == [finding_ref]


@pytest.mark.asyncio
@pytest.mark.parametrize("attack", ["finding-ref", "conclude"])
async def test_supported_assessment_cannot_bypass_formal_gates(tmp_path, attack):
    class Attack(ScopedInvestigation):
        def general(self, payload):
            turn = super().general(payload)
            if self.gda_calls == 2:
                inputs = payload["decision_input"]
                assert inputs["conclude_eligible"] is False
                [basis] = payload["feedback"].agent_assessment.basis_assessment_refs
                if attack == "finding-ref":
                    turn["hypotheses"] = [
                        {
                            "ref": "h1",
                            "mechanism": CE_MTU,
                            "assessment": "SUPPORTED",
                            "rationale": "Try citing an Assessment as a formal Finding.",
                            "finding_refs": [basis],
                            "fault_targets": ["CE"],
                        }
                    ]
                else:
                    turn.pop("abstain")
                    turn["hypotheses"] = [
                        {
                            "ref": "h1",
                            "mechanism": CE_MTU,
                            "assessment": "PROPOSED",
                            "rationale": "Claim that the open assessment covers the finding basis.",
                            "fault_targets": ["CE"],
                            "explanation_status": "ADEQUATE",
                        }
                    ]
                    turn["proposal"] = {
                        "decision": "CONCLUDE",
                        "case_revision": inputs["case_revision"],
                        "scope_revision": inputs["scope_revision"],
                        "evidence_version": inputs["evidence_version"],
                        "selected_hypotheses": ["h1"],
                        "explained_symptoms": ["sym-1"],
                        "causal_adequacy": {
                            "rationale": "Try using open support.",
                            "finding_refs": [basis],
                        },
                        "anchors": [
                            {
                                "hypothesis_ref": "h1",
                                "kind": "NON_CONFIGURATION",
                                "device": "CE",
                                "subject_key": "CE.eth0",
                                "evidence_ref": basis,
                                "finding_refs": [basis],
                                "contribution": "Try an Assessment as a formal basis.",
                            }
                        ],
                    }
            return turn

    model = Attack(fact_steps(CE_MTU, "SUPPORTED"), targets=[{"device": "CE"}], question=CE_MTU)
    result, report, _ = await run(tmp_path, model)
    assert report["agent_assessment"]["status"] == "SUPPORTED"
    assert result.diagnosis_result is None
    code = "INVALID_FINDING_REFS" if attack == "finding-ref" else "C1_INCOMPLETE_CAUSAL_BASIS"
    assert any(code in str(row) for row in event_rows(result, "diagnosis_correction"))


@pytest.mark.asyncio
async def test_first_tier_downgrade_of_original_cause_is_rejected(tmp_path):
    model = ScopedInvestigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [fact(CE_MTU)]}},
            {
                "action": {
                    "kind": "STOP",
                    "reason": "No valid assignment-level classification was supplied.",
                }
            },
        ],
        targets=[{"device": "CE"}],
        question=ACTUAL,
    )
    _, report, _ = await run(tmp_path, model)
    assert report["agent_assessment"]["status"] == "UNDETERMINED"
    assert [row["code"] for row in report["rejected_assessments"]] == ["TARGET_TIER_MISMATCH"]
