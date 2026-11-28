"""A.4 production tests through the Application and StructuredModel payload."""

from __future__ import annotations

from datetime import timedelta

import pytest
from test_p4_a_1_vertical_slices import _app
from test_p4_a_2_vertical_slices import (
    CE_MTU,
    ISP_MTU,
    ROUTE,
    WITNESS,
    cli,
    event_rows,
    inspect,
    ref,
    retain,
    run,
    seen_observation,
)
from test_p4_a_3_vertical_slices import (
    ACTUAL,
    CAUSAL_SCOPE,
    ScopedInvestigation,
    discriminative_read,
    fact,
    fact_steps,
)

from anthill.case.orchestration.verification_host import VerificationHost
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource

# Application, fake Docker transport, real admission and persistence.
ROUTE_STATEMENT = "The exact CE route 10.10.10.0/24 exists in Loc-RIB."
ROUTE_READ = {
    "device": "CE",
    "operation": "READ_BGP_ROUTE",
    "scope": {key: ROUTE[key] for key in ("vrf", "afi_safi", "table")},
    "args": {"prefix": ROUTE["prefix"]},
    "purpose": "Check the exact route in CE Loc-RIB",
}
ROUTE_CLAIM = {
    "role": "DECISIVE",
    "relevance": "Determine the presence of the exact route in the authorized table.",
    "addresses_refs": ["h1", "cu-route"],
    "claim": {
        "predicate": "EXISTS",
        "subject": {"object_type": "BGP_ROUTE", "identity": ROUTE},
        "scope": {"device": "CE"},
    },
}


def stop_report(report, kind, reason):
    investigation = report["investigation"]
    assert investigation["assessment_stop"] == {"kind": kind, "reason_code": reason}
    return investigation


@pytest.mark.asyncio
@pytest.mark.parametrize(("judgment", "kind"), [
    ("SUPPORTED", "SUFFICIENT"), ("REFUTED", "REFUTATION"),
])
async def test_terminal_fact_completes_multistep_chain_without_another_model_call(
    tmp_path, judgment, kind,
):
    statement = CE_MTU if judgment == "SUPPORTED" else "CE eth0 has MTU 1400."
    model = ScopedInvestigation(fact_steps(statement, judgment)[:-1],
                                targets=[{"device": "CE"}], question=statement)
    result, report, _ = await run(tmp_path, model)
    info = stop_report(report, kind, f"CURRENT_ASSESSMENT_{judgment}")
    assert len(model.actor_inputs) == report["rounds"] == 5
    assert info["resource_usage"]["LLM_CALL"] == 5
    assert info["resource_usage"]["EVIDENCE_ACCESS"] == 2
    assert info["resource_usage"]["MODEL_RAW_BYTES"] > 0
    assert info["physical_reads"] == 1
    assert info["material_progress_cycles"] == 1
    assert report["agent_assessment"]["formal_status"] == "UNKNOWN"
    assert report["formal_stop_reason"] == "NO_FORMAL_OBLIGATION_PROPOSED"
    assert not report["finding_refs"]
    assert result.diagnosis_result is None
    assert all(p["progress"].investigation.consecutive_no_progress == 0
               for p in model.actor_inputs)


@pytest.mark.asyncio
async def test_ospf_read_targets_missing_witness_and_preserves_provisional(tmp_path):
    class Causal(ScopedInvestigation):
        tier = 3
        causal_scope = "ACTUAL_FAULT_CONTRIBUTION"
        assessment_scope = CAUSAL_SCOPE

    def premise(statement, role="FACTUAL", **fields):
        return {
            "statement": statement, "premise_role": role, "assessment": "UNRESOLVED",
            "tier": 3, "causal_scope": Causal.causal_scope, "conclusion_scope": CAUSAL_SCOPE,
            "explanation": "The scoped event still needs field coverage.",
            **fields,
        }

    def value(device, statement):
        def assess(p, _):
            return {"action": {"kind": "EVALUATE", "assessments": [premise(
                statement, assessment="SUPPORTED",
                span_refs=[p["context"]["retained_spans"][0]["span_id"]],
            )]}}
        return [
            lambda p, _: discriminative_read(p, statement, action=cli(device)),
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": inspect(seen_observation(p, device)),
                }
            },
            lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
            assess,
        ]

    def seek(p, _):
        current = p["progress"].agent_assessment
        assert current.status == "PROVISIONAL"
        assert "ACTUAL_MECHANISM_WITNESS_REQUIRED" in current.reason_codes
        assert {ref(p, CE_MTU), ref(p, ISP_MTU)}.isdisjoint(current.investigation_premise_refs)
        assert ref(p, "Auxiliary inventory") not in current.investigation_premise_refs
        return discriminative_read(p, WITNESS, action={**cli("CE", "show ip ospf neighbor json"),
                                           "purpose": "Look for scoped DBD rejection evidence"},
                                   witness=True)

    model = Causal(
        [
            {
                "action": {
                    "kind": "EVALUATE",
                    "assessments": [
                        premise(CE_MTU),
                        premise(ISP_MTU),
                        premise("Endpoint relationship", "STRUCTURAL"),
                        premise("Receiver applies the check", "MECHANISM_CONDITION"),
                        premise(WITNESS, "MECHANISM_WITNESS"),
                        premise("Auxiliary inventory", necessity="AUXILIARY"),
                    ],
                }
            },
            *value("CE", CE_MTU),
            *value("ISP", ISP_MTU),
            seek,
            {
                "action": {
                    "kind": "STOP",
                    "reason": "The authorized neighbor query gives no DBD rejection coverage.",
                }
            },
        ],
        targets=[{"device": "CE"}, {"device": "ISP"}],
        question=ACTUAL,
    )
    result, report, _ = await run(
        tmp_path, model, configure_docker=lambda script: script.replace(
            "sys.stdout.write(CE_IF)",
            "sys.stdout.write(CE_IF.replace('1500', '9000') if args[1] == 'f' * 64 else CE_IF)",
        ),
    )
    info = stop_report(report, "EPISTEMIC", "PLANNER_NO_EFFECTIVE_INVESTIGATION")
    assert len(event_rows(result, "verification_read_admitted")) == info["physical_reads"] == 3
    assert len(info["gap_refs"]) == 3
    assert not report["agent_assessment"]["witness_refs"]
    assert report["agent_assessment"]["status"] == "PROVISIONAL"
    assert len(info["acquisition_directions"]) == 3


@pytest.mark.asyncio
async def test_skill_observation_repetition_and_aliases_reach_checkpoint_limit(tmp_path):
    skill = {
        "action": {
            "kind": "LOAD_SKILL",
            "request": {"skill_id": "diagnostic.ospf", "section": "adjacency"},
        }
    }
    statement = "CE eth0 has MTU 1400."

    def reuse(p, _):
        return discriminative_read(p, statement)

    model = ScopedInvestigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [fact(statement)]}},
            reuse,
            reuse,
            skill,
            skill,
            {
                "action": {
                    "kind": "EVALUATE",
                    "assessments": [fact("Another way to word the still unresolved target.")],
                }
            },
        ],
        targets=[{"device": "CE"}],
        question=statement,
    )
    result, report, _ = await run(tmp_path, model)
    info = stop_report(report, "EPISTEMIC", "INVESTIGATION_NO_PROGRESS")
    assert info["consecutive_no_progress"] == 3
    assert info["material_progress_cycles"] == 0
    assert info["physical_reads"] == info["observation_reuses"] == 1
    assert info["skill_loads"] == info["skill_reuses"] == 1
    assert info["repeated_actions"] == 2
    assert len(event_rows(result, "verification_read")) == 1
    assert report["agent_assessment"]["status"] == "UNDETERMINED"


@pytest.mark.asyncio
async def test_current_feedback_suppresses_same_run_dispatch_without_new_material(tmp_path):
    class Repeat(ScopedInvestigation):
        first_dispatch = None

        def general(self, payload):
            turn = super().general(payload)
            if self.gda_calls == 1:
                self.first_dispatch = turn["action"]
            if self.gda_calls == 2:
                return {"hypotheses": [], "critical_unknowns": [],
                        "action": self.first_dispatch}
            return turn

    model = Repeat(fact_steps(CE_MTU, "SUPPORTED")[:-1], targets=[{"device": "CE"}],
                   question=CE_MTU)
    result, report, _ = await run(tmp_path, model)
    [reuse] = event_rows(result, "verification_assessment_feedback_reused")
    assert model.gda_report is not None
    assert reuse["source_goal_id"] == report["goal_id"] == model.gda_report.goal_id
    assert reuse["requested_goal_id"] != report["goal_id"]
    assert len(event_rows(result, "verification_assignment")) == 1
    assert len(model.actor_inputs) == 5


class Hybrid(ScopedInvestigation):
    def general(self, payload):
        turn = super().general(payload)
        if turn["action"]["kind"] == "VERIFY_OPEN":
            action = turn["action"]
            turn["action"] = {
                "kind": "VERIFY_FORMAL",
                "requested_operation": "READ_BGP_ROUTE",
                "targets": action["targets"],
                "question": action["question"],
                "purpose": action["purpose"],
                "assessment_tier": action["assessment_tier"],
                "assessment_scope": action["assessment_scope"],
                "causal_scope": action["causal_scope"],
                "assessment_conjuncts": action["assessment_conjuncts"],
                "hypothesis_ref": action["hypothesis_ref"],
                "investigate_question": "cu-route",
            }
            turn["critical_unknowns"] = [{
                "ref": "cu-route", "question": action["question"],
                "hypothesis_refs": ["h1"],
            }]
        return turn


def direct_fact(**fields):
    """Build a DirectAssessment compatible with VERIFY_FORMAL hybrid runs."""
    data = {
        key: value
        for key, value in fact(ROUTE_STATEMENT, **fields).items()
        if key not in {"statement", "tier", "conclusion_scope"}
    }
    if "evidence_refs" in data:
        data["basis_refs"] = data.pop("evidence_refs")
    return data


@pytest.mark.asyncio
async def test_sufficient_open_assessment_keeps_formal_obligation_live(tmp_path):
    def support(p, _):
        return {"action": {"kind": "EVALUATE", "assessments": [direct_fact(
            assessment="SUPPORTED",
            evidence_refs=p["context"]["read_feedback"]["evidence_refs"],
        )]}}

    def formal(p, _):
        assert p["progress"].investigation.assessment_stop.kind == "SUFFICIENT"
        assert not p["progress"].formal_answered
        return {"action": {"kind": "EVALUATE", "claims": [ROUTE_CLAIM]}}

    model = Hybrid(
        [
            {"action": {"kind": "EVALUATE", "assessments": [direct_fact()]}},
            lambda p, _: discriminative_read(
                p, ROUTE_STATEMENT, action=ROUTE_READ, kind="READ_NETWORK"
            ),
            support,
            formal,
        ],
        targets=[ROUTE],
        question=ROUTE_STATEMENT,
    )
    _, report, _ = await run(tmp_path, model)
    stop_report(report, "SUFFICIENT", "CURRENT_ASSESSMENT_SUPPORTED")
    assert report["stop_reason"] == report["formal_stop_reason"] == "GOAL_ANSWERED"
    assert report["status"] == "ANSWERED"
    assert report["obligations"][0]["status"] == "DISCHARGED"
    assert len(report["finding_refs"]) == 1


@pytest.mark.asyncio
async def test_formal_answer_does_not_finish_an_unresolved_open_lane(tmp_path):
    def still_open(p, _):
        assert p["progress"].formal_answered
        assert p["progress"].agent_assessment.status == "UNDETERMINED"
        assert p["progress"].investigation.assessment_stop is None
        return {
            "action": {
                "kind": "STOP",
                "reason": "The route result does not supply the additional material.",
            }
        }

    model = Hybrid(
        [
            {
                "action": {
                    "kind": "EVALUATE",
                    "claims": [ROUTE_CLAIM],
                    "assessments": [direct_fact()],
                }
            },
            still_open,
        ],
        targets=[ROUTE],
        question=ROUTE_STATEMENT,
    )
    _, report, _ = await run(tmp_path, model)
    stop_report(report, "EPISTEMIC", "PLANNER_NO_EFFECTIVE_INVESTIGATION")
    assert report["status"] == "ANSWERED"
    assert report["rounds"] == 2


@pytest.mark.asyncio
async def test_resource_stop_preserves_budget_reason_and_open_state(tmp_path):
    model = ScopedInvestigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [fact(CE_MTU)]}},
            lambda p, _: discriminative_read(p, CE_MTU),
            {
                "action": {
                    "kind": "STOP",
                    "reason": "The Case cannot authorize a read under the remaining quota.",
                }
            },
        ],
        targets=[{"device": "CE"}],
        question=CE_MTU,
    )
    result, report, _ = await run(tmp_path, model, quota_overrides={
        BudgetResource.NETWORK_READ: 0,
    })
    info = stop_report(report, "RESOURCE", "NETWORK_READ_CASE_EXHAUSTED")
    assert info["unavailable_actions"] == 1
    assert not event_rows(result, "verification_read")
    assert report["agent_assessment"]["status"] == "UNDETERMINED"


@pytest.mark.asyncio
async def test_hard_deadline_applies_to_unfinished_chain(tmp_path, monkeypatch):
    original = VerificationHost.remaining_seconds

    def expire(host, assignment):
        return 0.0 if getattr(host, "fixture_expired", False) else original(host, assignment)

    monkeypatch.setattr(VerificationHost, "remaining_seconds", expire)
    original_admit = VerificationHost.admit

    def admit(host, assignment, proposal):
        result = original_admit(host, assignment, proposal)
        if proposal.assessments:
            host.fixture_expired = True
        return result

    monkeypatch.setattr(VerificationHost, "admit", admit)
    model = ScopedInvestigation([{"action": {"kind": "EVALUATE", "assessments": [fact(CE_MTU)]}}],
                                targets=[{"device": "CE"}], question=CE_MTU)
    _, report, _ = await run(tmp_path, model)
    stop_report(report, "RESOURCE", "DEADLINE_REACHED")
    assert report["stop_reason"] == "DEADLINE_REACHED"
    assert len(model.actor_inputs) == 1


@pytest.mark.asyncio
async def test_expired_basis_cannot_be_used_as_a_stop_candidate(tmp_path, monkeypatch):
    original = VerificationHost.admit

    def expire_after_admission(host, assignment, proposal):
        result = original(host, assignment, proposal)
        if any(item.assessment == "SUPPORTED" for item in proposal.assessments):
            now = host.now
            host.now = lambda: now() + timedelta(seconds=601)
        return result

    monkeypatch.setattr(VerificationHost, "admit", expire_after_admission)
    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED"), targets=[{"device": "CE"}], question=CE_MTU,
    )
    # This fixture advances the Host clock after receipt-bound admission.
    app, _ = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:a4-expire", scenario_id="scenario:a4-expire", question=CE_MTU,
        requested_read_devices={"CE", "ISP"},
    ))
    [report] = event_rows(result, "verification_report")
    assert report["agent_assessment"]["status"] != "SUPPORTED"
    assert report["investigation"]["assessment_stop"]["kind"] != "SUFFICIENT"


@pytest.mark.asyncio
async def test_epistemic_stop_can_be_followed_by_formal_discharge(tmp_path):
    def formal(p, _):
        assert p["progress"].investigation.assessment_stop.kind == "EPISTEMIC"
        return {"action": {"kind": "EVALUATE", "claims": [ROUTE_CLAIM]}}

    model = Hybrid(
        [
            {"action": {"kind": "EVALUATE", "assessments": [direct_fact()]}},
            {
                "action": {
                    "kind": "STOP",
                    "reason": "No discriminating open assessment has been proposed.",
                }
            },
            formal,
            # The newly committed observation allows a fresh assessment checkpoint.
            {
                "action": {
                    "kind": "STOP",
                    "reason": "Return the formal result and keep the open plan unresolved.",
                }
            },
        ],
        targets=[ROUTE],
        question=ROUTE_STATEMENT,
    )
    _, report, _ = await run(tmp_path, model)
    assert report["status"] == "ANSWERED"
    assert report["obligations"][0]["status"] == "DISCHARGED"
    assert report["agent_assessment"]["status"] == "UNDETERMINED"
    stop_report(report, "EPISTEMIC", "PLANNER_NO_EFFECTIVE_INVESTIGATION")


@pytest.mark.asyncio
async def test_formal_capability_boundary_leaves_open_investigation_available(
    tmp_path, monkeypatch,
):
    from anthill.case.orchestration.verification_host import CAPABILITY_GAP_CODES
    from anthill.verification.checkers.runtime import VerificationRuntime

    monkeypatch.setattr(VerificationRuntime, "checker_ids", property(lambda _: frozenset()))
    script = [
        {
            "action": {
                "kind": "EVALUATE",
                "claims": [ROUTE_CLAIM],
                "assessments": [direct_fact()],
            }
        },
        lambda p, _: discriminative_read(
            p, ROUTE_STATEMENT, action=ROUTE_READ, kind="READ_NETWORK"
        ),
    ]

    def support(p, _):
        assert p["progress"].findings == ()
        assert not p["progress"].formal_answered
        assert p["context"]["read_feedback"]["evidence_refs"]
        return {"action": {"kind": "EVALUATE", "assessments": [direct_fact(
            assessment="SUPPORTED",
            evidence_refs=p["context"]["read_feedback"]["evidence_refs"],
        )]}}

    model = Hybrid([*script, support], targets=[ROUTE], question=ROUTE_STATEMENT)
    _, report, _ = await run(tmp_path, model)
    stop_report(report, "SUFFICIENT", "CURRENT_ASSESSMENT_SUPPORTED")
    assert report["formal_stop_reason"] in CAPABILITY_GAP_CODES
    assert report["unresolved_unknown_refs"] == ["cu-route"]
    assert report["agent_assessment"]["formal_status"] == "UNKNOWN"
    assert report["status"] == "UNRESOLVED"


@pytest.mark.asyncio
async def test_refresh_text_alone_cannot_bypass_exact_reuse(tmp_path):
    def arbitrary(p, _):
        return discriminative_read(p, CE_MTU, action={**cli(), "refresh_reason": "Try again."})

    model = ScopedInvestigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [fact(CE_MTU)]}},
            lambda p, _: discriminative_read(p, CE_MTU),
            arbitrary,
            {
                "action": {
                    "kind": "STOP",
                    "reason": "The same fresh query cannot resolve the remaining gap.",
                }
            },
        ],
        targets=[{"device": "CE"}],
        question=CE_MTU,
    )
    result, report, _ = await run(tmp_path, model)
    [denied] = event_rows(result, "verification_read_rejected")
    assert denied["reason"] == "REFRESH_REQUIRES_TEMPORAL_PLAN_OR_CURRENT_CONFLICT"
    assert report["investigation"]["physical_reads"] == 1


@pytest.mark.asyncio
async def test_supported_constituent_and_foreign_ref_cannot_start_an_open_read(tmp_path):
    second = "CE eth0 has OSPF enabled."

    def support_one(p, _):
        span = p["context"]["retained_spans"][0]["span_id"]
        return {"action": {"kind": "EVALUATE", "assessments": [
            fact(CE_MTU, assessment="SUPPORTED", span_refs=[span]), fact(second),
        ]}}

    def resolved(p, _):
        assert ref(p, CE_MTU) not in p["progress"].investigation.gap_refs
        return {
            "action": {"kind": "READ_CLI", "request": cli(), "investigation_refs": [ref(p, CE_MTU)]}
        }

    def support_second(p, _):
        info = p["progress"].investigation
        assert {item.reason for item in info.feedback} == {
            "INVALID_INVESTIGATION_PREMISE_REF", "INVESTIGATION_PREMISE_NOT_CURRENT_GAP",
        }
        span = p["context"]["retained_spans"][0]["span_id"]
        return {
            "action": {
                "kind": "EVALUATE",
                "assessments": [fact(second, assessment="SUPPORTED", span_refs=[span])],
            }
        }

    model = ScopedInvestigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [fact(CE_MTU), fact(second)]}},
            *fact_steps(CE_MTU, "SUPPORTED")[1:4],
            support_one,
            resolved,
            {
                "action": {
                    "kind": "READ_CLI",
                    "request": cli(),
                    "investigation_refs": ["premise:foreign"],
                }
            },
            support_second,
            {
                "action": {
                    "kind": "STOP",
                    "reason": "Both constituents have been assessed separately.",
                }
            },
        ],
        targets=[{"device": "CE"}],
        question=f"{CE_MTU} AND {second}",
    )
    model.assessment_conjuncts = (CE_MTU, second)
    _, report, _ = await run(tmp_path, model)
    info = stop_report(report, "SUFFICIENT", "CURRENT_ASSESSMENT_SUPPORTED")
    assert info["physical_reads"] == 1
    assert info["material_progress_cycles"] == 2
