"""Run Verifier investigation through Application, the real Gateway, and SQLite."""

from collections import Counter
from typing import Any, cast

import pytest
from test_p4_a_1_vertical_slices import _app

from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus

OSPF_COMMAND = "show ip ospf interface json"
ROUTE = {
    "device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
    "prefix": "10.10.10.0/24",
}
CE_MTU = "The CE interface eth0 reports MTU 1500."
ISP_MTU = "The ISP interface eth0 reports MTU 9000."
WITNESS = "The receiving side rejected a DBD from the target neighbor due to MTU."


def premise(statement, role="FACTUAL", **fields):
    return {
        "statement": statement,
        "premise_role": role,
        "tier": 3,
        "causal_scope": "ACTUAL_FAULT_CONTRIBUTION",
        "conclusion_scope": "Current CE–ISP eth0 OSPF adjacency",
        "assessment": "UNRESOLVED",
        "explanation": "The relevant field evidence is still needed.",
        **fields,
    }


def cli(device="CE", command=OSPF_COMMAND):
    return {"device": device, "command": command, "purpose": "Measure the local OSPF interface MTU"}


def inspect(observation_id):
    return {
        "operation": "read", "observation_ids": [observation_id], "stream": "stdout",
        "line": 1, "structure_mode": "json_object",
    }


def retain(payload):
    window = payload["evidence_access_feedback"]["windows"][0]
    return {"operation": "retain", "receipt_id": window["receipt_id"]}


class Investigation:
    def __init__(self, steps, *, targets, gda_reads=False, question=None):
        self.steps = iter(steps)
        self.targets = targets
        self.gda_reads = gda_reads
        self.question = question or "Did an MTU mismatch contribute to the OSPF adjacency failure?"
        self.gda_calls = 0
        self.actor_inputs = []
        self.receipt = None
        self.gda_report = None

    async def propose(self, role, instructions, payload, schema):
        if role == "diagnosis.scoping":
            return schema.model_validate({"goal": {"symptoms": [{
                "symptom_id": "sym-1", "description": self.question, "object_hints": ["CE", "ISP"],
            }]}})
        if role == "diagnosis.general":
            return schema.model_validate(self.general(payload))
        assert role == "diagnosis.verifier"
        action = schema.model_json_schema()["properties"]["action"]
        assert {"READ_NETWORK", "READ_CLI", "INSPECT_EVIDENCE", "LOAD_SKILL"} <= (
            action["discriminator"]["mapping"].keys()
        )
        assert "mechanism witness" in instructions
        self.actor_inputs.append(payload)
        step = next(self.steps)
        fields = step(payload, self) if callable(step) else step
        return schema.model_validate(fields)

    def general(self, payload):
        self.gda_calls += 1
        turn = {"hypotheses": [], "critical_unknowns": []}
        hypotheses = [{
            "ref": "h1", "mechanism": self.question,
            "rationale": "The reported symptom motivates a scoped investigation.",
            "fault_targets": ["CE"],
        }]
        dispatch = {
            "kind": "VERIFY_OPEN",
            "question": self.question, "purpose": "CONFIRM_MECHANISM",
            "hypothesis_ref": "h1",
            "targets": self.targets,
        }
        pack = payload["context_pack"]
        if self.gda_reads and self.gda_calls <= 3:
            if self.gda_calls == 1:
                return {**turn, "hypotheses": hypotheses, "action": {"kind": "READ_CLI", "request": cli()}}
            if self.gda_calls == 2:
                observation_id = pack["read_feedback"]["observation_id"]
                return {**turn, "action": {"kind": "INSPECT_EVIDENCE", "request": inspect(observation_id)}}
            self.receipt = pack["evidence_access_feedback"]["windows"][0]["receipt_id"]
            return {**turn, "action": dispatch}
        if self.gda_calls == 1:
            return {**turn, "hypotheses": hypotheses, "action": dispatch}
        if payload.get("feedback") is not None:
            self.gda_report = payload["feedback"]
        return {**turn, "action": {
            "kind": "ABSTAIN",
            "reason": "Record the scoped investigation and its remaining gaps.",
        }}


def event_rows(result: CaseRunResult, kind: str) -> list[dict[str, Any]]:
    return [
        cast(dict[str, Any], event["payload"])
        for event in result.diagnosis_trace if event["kind"] == kind
    ]


async def run(tmp_path, model, *, configure_docker=None, **app_options):
    app, store = _app(tmp_path, model, **app_options)
    if configure_docker:
        script = tmp_path / "fake_docker_p4a1.py"
        script.write_text(configure_docker(script.read_text()))
    result = await app.start(StartDiagnosisCommand(
        case_id="case:p4a2", scenario_id="scenario:p4a2", question=model.question,
        requested_read_devices=("CE", "ISP"),
    ))
    reports = event_rows(result, "verification_report")
    assert len(reports) == 1, result.diagnosis_trace[-5:]
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-5:]
    return result, reports[0], store


def records(payload):
    return {row.proposal.statement: row for row in payload["progress"].admitted_assessments}


def ref(payload, statement):
    return records(payload)[statement].premise_id


def seen_observation(payload, device):
    return next(row["observation_id"] for row in payload["context"]["observation_summary"]
                if row["device"] == device)


@pytest.mark.asyncio
async def test_direct_report_answers_only_its_original_question_without_raw_redelivery(tmp_path):
    question = "Does CE eth0 report MTU 1500?"

    class DirectHandoff(Investigation):
        def general(self, payload):
            turn = super().general(payload)
            if self.gda_calls == 1:
                turn["critical_unknowns"] = [
                    {"ref": "original", "question": question, "hypothesis_refs": ["h1"]},
                    {"ref": "different", "question": "Is another interface down?",
                     "hypothesis_refs": ["h1"]},
                ]
                turn["action"]["investigate_question"] = "original"
                return turn
            [answer] = payload["decision_input"]["investigation_focus"][
                "applicable_direct_report_answers"
            ]
            expected = answer["basis_ref"]
            wrong_question = self.gda_calls == 2
            if not wrong_question:
                assert payload["admission_feedback"]["code"] == "INVALID_QUESTION_ANSWER_BASIS"
                turn["hypotheses"] = [{
                    "ref": "h1", "rationale": "The measured value now informs the candidate.",
                }]
            turn["question_dispositions"] = [{
                "question_ref": "different" if wrong_question else "original",
                "outcome": "ANSWERED",
                "answer": "CE eth0 reports MTU 1500.",
                "reason": "Use the current delegated assessment.",
                "basis_refs": [expected, *self.gda_report.span_refs],
            }]
            return turn

    def read_window(payload, _):
        return {"action": {"kind": "INSPECT_EVIDENCE",
                           "request": inspect(seen_observation(payload, "CE"))}}

    def answer(payload, _):
        window = payload["evidence_access_feedback"]["windows"][0]
        return {"action": {"kind": "EVALUATE", "assessments": [{
            "assessment": "SUPPORTED", "basis_refs": [window["receipt_id"]],
            "explanation": "CE eth0 reports MTU 1500.",
        }]}}

    model = DirectHandoff([
        {
            "goal_analysis": {
                "assessment_tier": 1,
                "assessment_scope": "CE eth0 MTU",
                "rationale": "The original question asks for the reported interface MTU.",
            },
            "action": {"kind": "READ_CLI", "request": cli()},
        }, read_window, answer,
    ], targets=[{"device": "CE"}], question=question)
    result, report, _ = await run(tmp_path, model)
    assert report["agent_assessment"]["status"] == "SUPPORTED"
    assert len(event_rows(result, "verification_read")) == 1
    assert not event_rows(result, "diagnosis_read")
    [assessment] = report["accepted_assessments"]
    outcomes = {row.ref: row for row in result.context_pack.epistemic_state.critical_unknowns}
    assert outcomes["original"].answer_basis_refs == (assessment["assessment_id"],)
    assert outcomes["original"].status == "OPEN"
    assert outcomes["different"].disposition == "OPEN"


@pytest.mark.asyncio
async def test_ospf_autonomous_cli_skill_spans_and_premise_branches(tmp_path):
    def decompose(payload, _):
        [skill] = payload["context"]["knowledge_slices"]
        assert skill["skill_id"] == "diagnostic.ospf"
        assert "Causal Assessment Checklist" in skill["content"]
        assert "receiving side checks" in skill["content"]
        return {"action": {"kind": "EVALUATE", "assessments": [
            premise(CE_MTU),
            premise(ISP_MTU),
            premise("Both interfaces belong to the reported adjacency.", "STRUCTURAL"),
            premise("The receiving interface applies the advertised MTU check.",
                    "MECHANISM_CONDITION", necessity="SUFFICIENT_BRANCH", alternative_group="mtu"),
            premise("Router ID collision prevented DBD negotiation.",
                    "MECHANISM_CONDITION", necessity="SUFFICIENT_BRANCH",
                    alternative_group="router-id"),
            premise("Both neighbors claim the same router ID.", "FACTUAL",
                    necessity="SUFFICIENT_BRANCH", alternative_group="router-id"),
            premise("An MTU exception applies in the relevant direction.", "RIVAL_EXPLANATION",
                    necessity="AUXILIARY", rival_relation="DEFEATER",
                    rival_disposition="UNRESOLVED"),
            premise("A router ID collision could independently explain the adjacency failure.",
                    "RIVAL_EXPLANATION", necessity="AUXILIARY", rival_relation="ALTERNATIVE",
                    rival_disposition="UNRESOLVED"),
            premise("Link loss may affect the adjacency independently.", "RIVAL_EXPLANATION",
                    necessity="AUXILIARY", rival_relation="CO_CONTRIBUTOR",
                    rival_disposition="MAY_COEXIST"),
        ]}}

    def update(payload, _, *, device, statement, mtu):
        evidence = payload["evidence_access_feedback"]
        assert f'"mtu": {mtu}' in evidence["retained_text"]
        span = evidence["span"]
        assert span in payload["context"]["retained_spans"]
        assert span["observation_id"] == seen_observation(payload, device)
        return {"action": {"kind": "EVALUATE", "assessments": [premise(
            statement, assessment="SUPPORTED",
            explanation=f"The archived interface JSON reports MTU {mtu} on {device}.eth0.",
            span_refs=[span["span_id"]],
        )]}}

    def archive_window(payload, _, *, mtu):
        text = payload["evidence_access_feedback"]["windows"][0]["text"]
        assert f'"mtu": {mtu}' in text
        return {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(payload)}}

    model = Investigation(
        [
            {
                "goal_analysis": {
                    "assessment_tier": 3,
                    "assessment_scope": "Current CE–ISP eth0 OSPF adjacency",
                    "causal_scope": "ACTUAL_FAULT_CONTRIBUTION",
                    "rationale": "The original question asks about actual contribution to the adjacency failure.",
                },
                "action": {
                    "kind": "LOAD_SKILL",
                    "request": {"skill_id": "diagnostic.ospf", "section": "adjacency"},
                }
            },
            decompose,
            lambda p, _: {
                "action": {
                    "kind": "EVALUATE",
                    "assessments": [
                        premise(
                            WITNESS,
                            "MECHANISM_WITNESS",
                            necessity="SUFFICIENT_BRANCH",
                            alternative_group="mtu",
                            requires_premise_refs=[ref(p, CE_MTU), ref(p, ISP_MTU)],
                        )
                    ],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "READ_CLI",
                    "request": cli(),
                    "investigation_refs": [ref(p, CE_MTU)],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": inspect(seen_observation(p, "CE")),
                }
            },
            lambda p, m: archive_window(p, m, mtu=1500),
            lambda p, m: update(p, m, device="CE", statement=CE_MTU, mtu=1500),
            lambda p, _: {
                "action": {
                    "kind": "READ_CLI",
                    "request": cli("ISP"),
                    "investigation_refs": [ref(p, ISP_MTU)],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": inspect(seen_observation(p, "ISP")),
                }
            },
            lambda p, m: archive_window(p, m, mtu=9000),
            lambda p, m: update(p, m, device="ISP", statement=ISP_MTU, mtu=9000),
            {
                "action": {
                    "kind": "STOP",
                    "reason": "No DBD rejection witness or discriminating combination was found.",
                }
            },
        ],
        targets=[{"device": "CE"}, {"device": "ISP"}],
    )
    result, report, store = await run(
        tmp_path, model, configure_docker=lambda script: script.replace(
            "sys.stdout.write(CE_IF)",
            "sys.stdout.write(CE_IF.replace('1500', '9000') if args[1] == 'f' * 64 else CE_IF)",
        ),
    )
    assert not event_rows(result, "diagnosis_read")
    reads = event_rows(result, "verification_read")
    assert [(row["request"]["device"], row["physical_reads"]) for row in reads] == [
        ("CE", 1), ("ISP", 1),
    ]
    assert all(row["initiator"] == "diagnosis.verifier" and row["executor"] for row in reads)
    assert all(row["error_code"] == "RAW_CLI_UNPARSED" for row in reads)
    assert report["rounds"] == 12
    assert len(report["span_refs"]) == len(report["observation_refs"]) == 2
    assert report["finding_refs"] == report["evidence_refs"] == []
    assert report["status"] == "UNRESOLVED"
    aggregate = report["agent_assessment"]
    assert aggregate["status"] == "PROVISIONAL"
    assert aggregate["formal_status"] == "UNKNOWN"
    assert "ACTUAL_MECHANISM_WITNESS_REQUIRED" in aggregate["reason_codes"]
    assert len(aggregate["basis_assessment_refs"]) == 2
    assert len(aggregate["unresolved_required_refs"]) == 1
    history = report["accepted_assessments"]
    assert Counter(row["proposal"]["assessment"] for row in history) == {
        "SUPPORTED": 2, "UNRESOLVED": 10,
    }
    for statement in [CE_MTU, ISP_MTU]:
        previous, current = [row for row in history if row["proposal"]["statement"] == statement]
        assert previous["premise_id"] == current["premise_id"]
        assert current["previous_assessment_ref"] == previous["assessment_id"]
        assert previous["plan_revision"] < current["plan_revision"]
    assert next(row["proposal"] for row in history if row["proposal"]["statement"] == WITNESS)[
        "assessment"
    ] == "UNRESOLVED"
    assert {row["proposal"]["alternative_group"] for row in history} == {None, "mtu", "router-id"}
    assert {row["proposal"]["rival_relation"] for row in history} == {
        None, "DEFEATER", "ALTERNATIVE", "CO_CONTRIBUTOR",
    }
    with store.transaction(write=False) as tx:
        assert all(tx.span(result.case_id, span) for span in report["span_refs"])
        _, case_budget = tx.budget(result.case_id, "VERIFICATION")
        assert case_budget.used["NETWORK_READ"] == 2
        # One interpretation, two GDA calls and twelve Verifier calls.
        assert case_budget.used["LLM_CALL"] == 15
        assert case_budget.used["MODEL_RAW_BYTES"] == 316
        assert case_budget.used["EVIDENCE_ACCESS"] == 4
        assert not case_budget.reservations


@pytest.mark.asyncio
async def test_open_goal_structured_read_checker_and_assessment_coexist(tmp_path):
    claim = {"predicate": "EXISTS", "subject": {"object_type": "BGP_ROUTE", "identity": ROUTE},
             "scope": {"device": "CE"}}

    def route_premise(statement, *args, **fields):
        return premise(statement, *args, conclusion_scope="CE default IPv4 Loc-RIB", **fields)

    def propose_claim(payload, _):
        assert payload["evidence_access_feedback"]["code"] == "OBSERVATION_OUTSIDE_ASSIGNMENT"
        evidence = payload["context"]["evidence_summary"]
        assert evidence and payload["context"]["read_feedback"]["evidence_refs"]
        assert any(item["fact"] for item in evidence)
        return {"action": {
            "kind": "EVALUATE",
            "claims": [{
                "claim": claim, "role": "DECISIVE", "relevance": "Check local route presence",
            }],
            "assessments": [route_premise(
                "The CE loc-RIB output shows a valid path for the prefix.", assessment="SUPPORTED",
                evidence_refs=[evidence[0]["evidence_id"]],
                explanation="Valid route entry observed.",
            )],
        }}

    def assess_finding(payload, _):
        [finding] = payload["progress"].findings
        [requirement] = payload["progress"].requirements
        assert payload["context"]["finding_summary"]
        return {"action": {"kind": "EVALUATE", "assessments": [
            route_premise("The exact CE loc-RIB route exists.", assessment="SUPPORTED",
                    finding_refs=[finding.finding_id], finding_claim=requirement["claim"],
                    explanation="The registered EXISTS assertion is true."),
            route_premise(WITNESS, "MECHANISM_WITNESS", assessment="SUPPORTED",
                    finding_refs=[finding.finding_id], finding_claim=requirement["claim"],
                    explanation="A route presence result cannot cover this witness."),
        ]}}

    model = Investigation(
        [
            {
                "action": {
                    "kind": "EVALUATE",
                    "assessments": [route_premise("The exact CE loc-RIB route exists.")],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "READ_NETWORK",
                    "request": {
                        "device": "CE",
                        "operation": "READ_BGP_ROUTE",
                        "scope": {key: ROUTE[key] for key in ("vrf", "afi_safi", "table")},
                        "args": {"prefix": ROUTE["prefix"]},
                        "purpose": "Observe the exact route",
                    },
                    "investigation_refs": [ref(p, "The exact CE loc-RIB route exists.")],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": inspect(seen_observation(p, "CE")),
                }
            },
            propose_claim,
            assess_finding,
            {
                "action": {
                    "kind": "STOP",
                    "reason": "The local route check leaves the open causal question unresolved.",
                }
            },
        ],
        targets=[ROUTE],
        question="Does the CE route state explain the current reachability issue?",
    )
    result, report, _ = await run(tmp_path, model)
    [read] = event_rows(result, "verification_read")
    assert read["evidence_refs"]
    assert report["current_finding_refs"] == report["finding_refs"]
    assert len(report["finding_refs"]) == 1
    assert report["status"] == "PARTIALLY_ANSWERED"
    assert report["agent_assessment"]["status"] == "PROVISIONAL"
    assert report["agent_assessment"]["formal_basis"] == {report["finding_refs"][0]: "TRUE"}
    assert report["agent_assessment"]["formal_status"] == "UNKNOWN"
    assert report["obligations"][0]["role"] == "AUXILIARY"
    assert len(report["accepted_assessments"]) == 3
    assert [issue["code"] for issue in report["rejected_assessments"]] == [
        "FINDING_PREMISE_MISMATCH",
    ]


@pytest.mark.asyncio
async def test_current_observation_reuse_and_actor_private_receipt(tmp_path):
    def check_rejected_and_request_own_window(payload, _):
        assert payload["evidence_access_feedback"]["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"
        assert payload["context"]["read_feedback"]["physical_reads"] == 0
        return {
            "action": {
                "kind": "INSPECT_EVIDENCE",
                "request": inspect(seen_observation(payload, "CE")),
            }
        }

    def cite_span(payload, _):
        [span] = payload["context"]["retained_spans"]
        return {"action": {"kind": "EVALUATE", "assessments": [
            premise(CE_MTU, assessment="SUPPORTED", span_refs=[span["span_id"]],
                    explanation="The independently delivered span shows mtu 1500."),
        ]}}

    model = Investigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [premise(CE_MTU)]}},
            lambda p, _: {
                "action": {
                    "kind": "READ_CLI",
                    "request": cli(),
                    "investigation_refs": [ref(p, CE_MTU)],
                }
            },
            lambda _, m: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": {"operation": "retain", "receipt_id": m.receipt},
                }
            },
            check_rejected_and_request_own_window,
            lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
            cite_span,
            {
                "action": {
                    "kind": "STOP",
                    "reason": "The field observation supports the local MTU premise.",
                }
            },
        ],
        targets=[{"device": "CE"}],
        gda_reads=True,
    )
    result, report, _ = await run(tmp_path, model)
    [shared] = event_rows(result, "diagnosis_read")
    [reused] = event_rows(result, "verification_observation_reused")
    assert shared["observation_id"] == reused["observation_id"] == report["observation_refs"][0]
    assert not event_rows(result, "verification_read")
    gda, verifier = event_rows(result, "evidence_window_delivered")
    assert gda["actor"] != verifier["actor"]
    assert gda["receipt_id"] != verifier["receipt_id"]
    assert model.gda_report.span_refs == tuple(report["span_refs"])


@pytest.mark.asyncio
async def test_host_rejects_overreach_chained_skill_only_and_cross_case_refs(tmp_path):
    candidate_id = "skill-inference"
    unknown = "An MTU exception applies in the relevant direction."

    class KnowledgeCase(Investigation):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.loaded = False

        def general(self, payload):
            if not self.loaded:
                self.loaded = True
                return {
                    "hypotheses": [], "critical_unknowns": [],
                    "action": {"kind": "LOAD_SKILL", "request": {"skill_id": "diagnostic.ospf"}},
                }
            result = super().general(payload)
            if result["action"]["kind"] in {"VERIFY_OPEN", "VERIFY_FORMAL"}:
                result["candidate_interpretations"] = [
                    {
                        "ref": candidate_id, "claim_text": "OSPF may check advertised MTU.",
                        "hypothesis_refs": ["h1"], "knowledge_refs": ["diagnostic.ospf"],
                    },
                    {
                        "ref": "derived-inference", "kind": "COMBINATION_INFERENCE",
                        "claim_text": "An MTU check would reject an incompatible packet.",
                        "hypothesis_refs": ["h1"], "depends_on_interpretations": [candidate_id],
                    },
                ]
            return result

    def initial(payload, _):
        assert not payload["context"].get("knowledge_slices")
        return {
            "action": {
                "kind": "EVALUATE",
                "assessments": [
                    premise(CE_MTU),
                    premise(unknown, "RIVAL_EXPLANATION", rival_relation="DEFEATER"),
                ],
            }
        }

    def read_cli(payload, _, *, device="CE", command=OSPF_COMMAND):
        return {
            "action": {
                "kind": "READ_CLI",
                "request": cli(device, command),
                "investigation_refs": [ref(payload, CE_MTU)],
            }
        }

    def attacks(payload, _):
        [skill] = payload["context"]["knowledge_slices"]
        kref = (f'{skill["skill_id"]}:{skill["section_id"]}@'
                f'{skill["skill_version"]}#{skill["content_digest"][:12]}')
        assert {row["ref"] for row in payload["candidate_interpretations"]} == {
            candidate_id, "derived-inference",
        }
        return {"action": {"kind": "EVALUATE", "assessments": [
            premise(CE_MTU, assessment="SUPPORTED", knowledge_refs=[kref]),
            premise(CE_MTU, assessment="SUPPORTED", interpretation_refs=["derived-inference"]),
            premise(CE_MTU, assessment="SUPPORTED", span_refs=["span:another-case"]),
            premise(CE_MTU, assessment="SUPPORTED",
                    finding_refs=[records(payload)[CE_MTU].assessment_id]),
            premise(CE_MTU, requires_premise_refs=[ref(payload, CE_MTU)]),
            premise(unknown, "RIVAL_EXPLANATION", rival_relation="DEFEATER",
                    requires_premise_refs=["premise:another-goal"]),
            premise(CE_MTU, tier=1, causal_scope=None),
        ]}}

    model = KnowledgeCase([
        initial,
        {"action": {"kind": "LOAD_SKILL", "request": {"skill_id": "diagnostic.ospf"}}},
        lambda p, m: read_cli(p, m, device="ISP"),
        lambda p, m: read_cli(p, m, device="NOT_AUTHORIZED"),
        lambda p, m: read_cli(p, m, command="configure terminal"),
        lambda p, m: read_cli(p, m, command="show shell"),
        lambda p, m: read_cli(p, m, command="show running-config"),
        attacks,
        {"action": {"kind": "STOP", "reason": "No usable field material was admitted."}},
    ], targets=[{"device": "CE"}])
    result, report, store = await run(tmp_path, model)
    assert not event_rows(result, "verification_read")
    denials = event_rows(result, "verification_read_rejected")
    assert len(denials) == 5
    assert denials[0]["reason"] == "OBSERVATION_OUTSIDE_ASSIGNMENT"
    assert denials[1]["reason"] == "device not readable: NOT_AUTHORIZED"
    assert "MODE_SWITCH_OR_WRITE_DENIED" in denials[2]["reason"]
    assert "COMMAND_FAMILY_DENIED" in denials[3]["reason"]
    assert "SENSITIVE_COMMAND_DENIED" in denials[4]["reason"]
    assert {issue["code"] for issue in report["rejected_assessments"]} == {
        "SKILL_ONLY_ASSESSMENT_REJECTED", "ASSESSMENT_REQUIRES_FIELD_EVIDENCE",
        "INVALID_SPAN_REFERENCE", "INVALID_FINDING_REFERENCE", "INVALID_PREMISE_DEPENDENCY",
        "ASSESSMENT_PLAN_CLASS_MISMATCH",
    }
    assert len(report["accepted_assessments"]) == 2
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
        assert not tx.findings(result.case_id)


@pytest.mark.asyncio
async def test_local_conflict_preserves_both_samples_and_pending_branch(tmp_path):
    def adjudicate(payload, _, *, state, coverage=False):
        span = payload["context"]["retained_spans"][0]["span_id"]
        mtu = 1500 if state == "SUPPORTED" else 9000
        assert f'"mtu": {mtu}' in payload["evidence_access_feedback"]["retained_text"]
        return {"action": {"kind": "EVALUATE", "assessments": [premise(
            CE_MTU, assessment=state, span_refs=[span],
            explanation=f"The sampled interface value {'matches' if state == 'SUPPORTED'
                                                         else 'differs from'} 1500.",
            coverage_explanation="Explicit field on CE.eth0 at the resample." if coverage else None,
        )]}}

    model = Investigation(
        [
            {
                "action": {
                    "kind": "EVALUATE",
                    "assessments": [
                        premise(CE_MTU),
                        premise(
                            WITNESS,
                            "MECHANISM_WITNESS",
                            necessity="SUFFICIENT_BRANCH",
                            alternative_group="mtu",
                        ),
                        premise(
                            "Alternate mechanism remains unknown.",
                            "MECHANISM_CONDITION",
                            necessity="SUFFICIENT_BRANCH",
                            alternative_group="other",
                        ),
                    ],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "READ_CLI",
                    "request": cli(),
                    "investigation_refs": [ref(p, CE_MTU)],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": inspect(seen_observation(p, "CE")),
                }
            },
            lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
            lambda p, m: adjudicate(p, m, state="SUPPORTED"),
            lambda p, _: {
                "action": {
                    "kind": "READ_CLI",
                    "request": {
                        **cli(),
                        "refresh_reason": "Compare consecutive CE interface samples.",
                    },
                    "sampling_intent": "TIME_SERIES",
                    "investigation_refs": [ref(p, CE_MTU)],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": inspect(seen_observation(p, "CE")),
                }
            },
            lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
            lambda p, m: adjudicate(p, m, state="REFUTED", coverage=True),
            {
                "action": {
                    "kind": "STOP",
                    "reason": "The two current-run measurements disagree. Preserve both.",
                }
            },
        ],
        targets=[{"device": "CE"}],
    )

    def vary_capture(script):
        counter = str(tmp_path / "sample_count")
        return script.replace(
            "        sys.stdout.write(CE_IF)",
            "        from pathlib import Path\n"
            f"        counter = Path({counter!r})\n"
            "        output = CE_IF.replace('1500', '9000') if counter.exists() else CE_IF\n"
            "        sys.stdout.write(output)\n"
            "        counter.touch()",
        )

    _, report, _ = await run(tmp_path, model, configure_docker=vary_capture)
    history = report["accepted_assessments"]
    positives = [row for row in history if row["proposal"]["assessment"] == "SUPPORTED"]
    negatives = [row for row in history if row["proposal"]["assessment"] == "REFUTED"]
    assert len(positives) == len(negatives) == 1
    assert report["conflicting_premise_refs"] == [positives[0]["premise_id"]]
    aggregate = report["agent_assessment"]
    assert aggregate["status"] == "UNDETERMINED"
    assert aggregate["blocking_conflict_refs"] == report["conflicting_premise_refs"]
    assert set(aggregate["observation_times"]) == set(report["observation_refs"])
    assert negatives[0]["premise_id"] == positives[0]["premise_id"]
    assert negatives[0]["grounding_span_refs"] != positives[0]["grounding_span_refs"]
    assert negatives[0]["previous_assessment_ref"] == positives[0]["assessment_id"]
    assert {row["proposal"]["alternative_group"] for row in history} == {None, "mtu", "other"}
    assert report["status"] == "UNRESOLVED"


@pytest.mark.asyncio
async def test_observation_lease_exhaustion_still_allows_cache_reuse(tmp_path):
    def attempt(payload, _, *, refresh=False):
        action = cli()
        if refresh:
            action["refresh_reason"] = "Request another independently sampled value."
        result = {
            "action": {
                "kind": "READ_CLI",
                "request": action,
                "investigation_refs": [ref(payload, CE_MTU)],
            }
        }
        if refresh:
            result["action"]["sampling_intent"] = "TIME_SERIES"
        return result

    model = Investigation([
        {"action": {"kind": "EVALUATE", "assessments": [premise(CE_MTU)]}},
        attempt,
        attempt,
        lambda p, m: attempt(p, m, refresh=True),
        {"action": {"kind": "STOP", "reason": "The physical read allowance is exhausted."}},
    ], targets=[{"device": "CE"}])
    result, report, store = await run(tmp_path, model, quota_overrides={
        BudgetResource.NETWORK_READ: 1, BudgetResource.VERIFY_STEP: 0,
    })
    assert len(event_rows(result, "verification_read")) == 1
    assert len(event_rows(result, "verification_observation_reused")) == 1
    [denial] = event_rows(result, "verification_read_rejected")
    assert denial["reason"] == "NETWORK_READ_CASE_EXHAUSTED"
    assert report["status"] == "UNRESOLVED"
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert not budget.reservations


@pytest.mark.asyncio
async def test_empty_raw_object_and_search_miss_cannot_refute_a_premise(tmp_path):
    def refute(payload, _):
        feedback = payload["evidence_access_feedback"]
        assert feedback["status"] == "OK" and feedback["windows"] == []
        [span] = payload["context"]["retained_spans"]
        return {"action": {"kind": "EVALUATE", "assessments": [premise(
            CE_MTU, assessment="REFUTED", span_refs=[span["span_id"]],
            coverage_explanation="The search returned no matching field.",
        )]}}

    model = Investigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [premise(CE_MTU)]}},
            lambda p, _: {
                "action": {
                    "kind": "READ_CLI",
                    "request": cli(),
                    "investigation_refs": [ref(p, CE_MTU)],
                }
            },
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": inspect(seen_observation(p, "CE")),
                }
            },
            lambda p, _: {"action": {"kind": "INSPECT_EVIDENCE", "request": retain(p)}},
            lambda p, _: {
                "action": {
                    "kind": "INSPECT_EVIDENCE",
                    "request": {
                        "operation": "search",
                        "observation_ids": [seen_observation(p, "CE")],
                        "query": "mtu",
                        "stream": "stdout",
                    },
                }
            },
            refute,
            {
                "action": {
                    "kind": "STOP",
                    "reason": "The capture did not cover the required interface field.",
                }
            },
        ],
        targets=[{"device": "CE"}],
    )
    _, report, _ = await run(
        tmp_path, model,
        configure_docker=lambda script: script.replace("sys.stdout.write(CE_IF)",
                                                       "sys.stdout.write('{}')"),
    )
    assert [issue["code"] for issue in report["rejected_assessments"]] == [
        "ASSESSMENT_REQUIRES_FIELD_EVIDENCE",
    ]
    assert [row["proposal"]["assessment"] for row in report["accepted_assessments"]] == [
        "UNRESOLVED",
    ]
    assert report["finding_refs"] == []


@pytest.mark.asyncio
async def test_case_denied_cli_cannot_be_signed_into_observation_grant(tmp_path):
    from anthill.case.policies.resolution import HostPolicy

    model = Investigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [premise(CE_MTU)]}},
            lambda p, _: {
                "action": {
                    "kind": "READ_CLI",
                    "request": cli(),
                    "investigation_refs": [ref(p, CE_MTU)],
                }
            },
            {"action": {"kind": "STOP", "reason": "CLI is explicitly denied by Case policy."}},
        ],
        targets=[{"device": "CE"}],
    )
    result, report, _ = await run(tmp_path, model, host_policy=HostPolicy(
        readable_devices={"CE", "ISP"}, allowed_operations={"READ_BGP_ROUTE"},
        denied_operations={"READ_CLI"},
    ))
    [assignment] = event_rows(result, "verification_assignment")
    assert assignment["observation_operations"] == ["READ_BGP_ROUTE"]
    [rejection] = event_rows(result, "verification_read_rejected")
    assert rejection["reason"] == "OBSERVATION_OPERATION_NOT_AUTHORIZED"
    assert report["observation_refs"] == []
