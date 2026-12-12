"""Offline C1-H transport qualification; fixture decisions never run against a provider."""

import json
from dataclasses import replace
from collections import Counter
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
from native_tool_fixture import stored_material
import pytest
from test_causal_reasoning_e0_worlds import (
    CLIENT,
    COMMON,
    EDGE,
    GAP,
    MATERIAL,
    MECHANISM,
    POOL,
    RIB,
    SCENARIOS,
    SERVER,
    TABLE,
    encoded,
)
from test_p3_s5_verification import events, sdk_role, working_windows
from test_p3_s5_verification import s5 as s5

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.report_admission import committed_report
from anthill.case.diagnosis_trace import runtime_source_identity
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.cognition import CognitionCommit
from anthill.ctbench import CTBenchCase
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CTBenchEnvironment
from anthill.diagnosis.hypothesis_verification.planner import PlannerExhausted

SKILL = "diagnostic.l3_reachability"
LOCAL = f"The public RIB at {EDGE} lacks an applicable route for {CLIENT}."
CAP = 5


def make_fixture(s5, slot):
    # No verdict, reference report, expected claims, or evaluator labels enter the fixture.
    target, disposition, _ = SCENARIOS[slot]
    packet = (
        None
        if target is None
        else {
            **COMMON,
            "lookup_destination": target,
            "forwarding_result": disposition,
        }
    )
    capture = encoded(
        {
            "provenance": "SYNTHETIC",
            "configured_nat_pool_address": POOL,
            "observation_scope": COMMON,
            "observed_packet": packet,
        }
    ).decode()
    materials = {RIB: TABLE, MATERIAL: capture}
    case = CTBenchCase(
        1,
        "synthetic:causal-e0",
        f"{CLIENT} cannot reach {SERVER}. Evaluate the return failure at {EDGE}.\n"
        "Route fault output format: fault node;destination IP;fault root cause. "
        "Fault root causes include: (1) missing static route. "
        "If multiple faults exist, report each one.\n"
        "Port fault output format: fault node;fault port;fault root cause. "
        "Fault root causes include: (1) interface protocol parameter error. "
        "If multiple faults exist, report each one.",
    )
    return s5.Fixture(
        case=case,
        actions=tuple(
            {"device": EDGE, "command": command, "purpose": "Acquire scoped material."}
            for command in materials
        ),
        replies={
            (EDGE, command): encoded(
                {
                    "status": "success",
                    "device_name": EDGE,
                    "command_executed": command,
                    "result": text,
                }
            )
            for command, text in materials.items()
        },
        catalog={EDGE: tuple(materials)},
        candidate={
            "hypotheses": [
                {
                    "mechanism": MECHANISM,
                    "rationale": "Candidate explanation.",
                    "fault_targets": [EDGE],
                }
            ]
        },
        goal={
            "coverage": "full_mechanism",
            "purpose": "challenge",
            "focus_devices": [EDGE],
            "question": "Independently assess the assigned mechanism for this incident.",
            "rationale": "Separate local facts from the actual fault contribution.",
        },
        handoff={
            "sufficiency": "PARTIAL",
            "summary": "Scoped synthetic materials are available.",
            "unresolved": ["The fault mechanism is not established."],
        },
        label="c1-h-neutral-fixture",
    )


def current_protocol_fixture(fixture):
    """A fresh production Mock uses today's typed HANDOFF, not the frozen request."""
    return replace(fixture, handoff={
        "handoff_readiness": "PARTIAL",
        "unresolved_premises": [{
            "premise": "The fault mechanism is not established.",
            "impact_on_diagnosis": "Independent verification remains necessary.",
        }],
    })


async def run_offline(s5, fixture, run_dir, offline_hva):
    fixture = current_protocol_fixture(fixture)
    from run_ctbench import CTBenchModel, _diagnose

    class SeedBoth(s5.S5Stage):
        def role_call_limit(self, role):
            # The research cap is not advertised as a remaining assignment budget.
            return None

        def controlled_actions(self, role, payload, tools):
            actions = super().controlled_actions(role, payload, tools)
            if role.startswith("# General Diagnosis Agent") and self.roles["gda"] == 2:
                [(name, goal)] = actions
                summary = payload["context_pack"]["materials"]
                wanted = [
                    row
                    for row in summary
                    if row["device"] == EDGE and row["command"] in {RIB, MATERIAL}
                ]
                assert len(wanted) == 2 and name == "verify"
                goal["reference_cues"] = [row["ref"] for row in wanted]
            return actions

    run_dir.mkdir(mode=0o700)
    stage = SeedBoth(fixture, run_dir, CAP, False, offline_hva, None)
    blocked = Counter()
    ctor = openai.AsyncOpenAI
    native = CTBenchModel.propose_tools

    def client(**kwargs):
        kwargs["max_retries"] = 0
        return ctor(
            **kwargs,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(stage.handle_async_request),
                trust_env=False,
                follow_redirects=False,
            ),
        )

    async def gate(model, role, instructions, messages, tools):
        if role == "diagnosis.verifier" and stage.roles["hva"] >= CAP:
            blocked["external_horizon"] += 1
            raise PlannerExhausted("C1_H_EXPERIMENT_HORIZON")
        return await native(model, role, instructions, messages, tools)

    environment = CTBenchEnvironment(
        s5.StaticReplay(fixture.replies, devices=(EDGE,)), command_catalog=fixture.catalog
    )
    store = SQLiteDomainStore(run_dir / "state.sqlite3")
    config = {
        "OPENAI_API_KEY": "c1-h-offline-placeholder",
        "OPENAI_BASE_URL": s5.PROVIDER,
        "ANTHILL_DEEPSEEK_THINKING": "false",
    }
    with (
        patch.object(openai, "AsyncOpenAI", client),
        patch.object(CTBenchModel, "propose_tools", gate),
        archive_sdk_http(run_dir, config["OPENAI_API_KEY"]),
    ):
        result = await _diagnose(
            SimpleNamespace(model=s5.MODEL),
            fixture.case,
            store,
            config,
            environment,
            "case:c1-h-offline:",
            stage_transport=stage,
        )
    assert stage.paid_requests == 0
    return result, store, blocked


@pytest.mark.asyncio
@pytest.mark.parametrize(("slot", "horizon"), [(0, False), (1, False), (2, False), (2, True)])
async def test_c1_h_real_host_roundtrip(s5, tmp_path, slot, horizon):
    target, disposition, expected = SCENARIOS[slot]
    reasons = (
        "At this edge the scoped return lookup uses the pool address and forwards.",
        "At this edge the scoped lookup on the private address is dropped for no matching route.",
        "The lookup address and forwarding disposition for the scoped return packet are unknown.",
    )
    evidence_statement = reasons[slot]
    run_dir = tmp_path / "c1-h"
    errors = []
    initial_windows = {}

    def scripted_check(turn, payload, menu):
        assert "report" in menu and "learn" in menu and "observe" in menu
        assert payload["execution_phase"] == "INVESTIGATION"
        if turn == 1:
            [initial_windows[RIB]] = working_windows(payload, RIB)
            [initial_windows[MATERIAL]] = working_windows(payload, MATERIAL)
        rib, capture = initial_windows[RIB], initial_windows[MATERIAL]
        assert rib["text"] == TABLE
        packet = json.loads(capture["text"])["observed_packet"]
        assert (None if packet is None else packet["lookup_destination"]) == target
        assert (None if packet is None else packet["forwarding_result"]) == disposition
        nodes = payload["context"]["cognition_graph"]["nodes"]
        claims = {x["statement"]: x for x in nodes if x["kind"] == "claim"}
        [hyp] = [x for x in nodes if x["kind"] == "hypothesis"]
        assert hyp["mechanism"] == MECHANISM and hyp["version"] == 1
        if turn == 1:
            assert claims == {} and payload["goal"]["verification_scope"] == "FULL_MECHANISM"
            assert "feedback" not in payload
            return [
                ("learn", {"skill_id": SKILL, "purpose": "Read general lookup semantics."}),
                (
                    "look",
                    {
                        "request": {
                            "operation": "search",
                            "observation_ids": [rib["ref"]],
                            "query": "Routing Table",
                        }
                    },
                ),
            ]
        if turn == 2:
            return [
                (
                    "claim",
                    {
                        "claims": [
                            {
                                "statement": LOCAL,
                                "status": "SUPPORTED",
                                "rationale": "The public RIB has two connected prefixes only.",
                                "basis_refs": [rib["evidence_ref"]],
                            },
                            {
                                "statement": evidence_statement,
                                "status": "SUPPORTED",
                                "rationale": "Scope this to the synthetic record.",
                                "basis_refs": [capture["evidence_ref"]],
                            },
                        ]
                    },
                )
            ]
        assert set(claims) >= {LOCAL, evidence_statement}
        if turn == 3:
            return [
                (
                    "relate",
                    {
                        "relations": [
                            {
                                "source_ref": claims[LOCAL]["version_ref"],
                                "target_ref": hyp["version_ref"],
                                "relation": "GROUNDS",
                                "reason": "The table fact is local, not a full mechanism.",
                            },
                            {
                                "source_ref": claims[evidence_statement]["version_ref"],
                                "target_ref": hyp["version_ref"],
                                "relation": ("REFUTES", "SUPPORTS", "GROUNDS")[slot],
                                "reason": evidence_statement,
                            },
                        ]
                    },
                )
            ]
        assert any(
            x["relation"] == ("REFUTES", "SUPPORTS", "GROUNDS")[slot]
            and x["source"]["ref"] == claims[evidence_statement]["ref"]
            for x in payload["context"]["cognition_graph"]["relations"]
        )
        if turn == 4:
            return [
                (
                    "observe",
                    {
                        "device": EDGE,
                        "command": RIB,
                        "purpose": "Verify the static fixture reread contract.",
                        "refresh_reason": "Exercise the permitted reread in the offline probe.",
                    },
                )
            ]
        assert turn == 5
        if horizon:
            return [
                (
                    "claim",
                    {
                        "claims": [
                            {
                                "statement": "The output is limited to the public view.",
                                "status": "SUPPORTED",
                                "basis_refs": [rib["evidence_ref"]],
                                "rationale": "The heading identifies the reported routing table.",
                            }
                        ]
                    },
                )
            ]
        return [
            (
                "report",
                {
                    "status": expected,
                    "rationale": evidence_statement,
                    "basis_refs": [rib["evidence_ref"], capture["evidence_ref"]],
                    "unresolved": [GAP] if slot == 2 else [],
                },
            )
        ]

    def offline_hva(*args):
        try:
            return scripted_check(*args)
        except Exception as exc:
            errors.append(exc)
            raise

    fixture = make_fixture(s5, slot)
    result, store, blocked = await run_offline(s5, fixture, run_dir, offline_hva)
    if errors:
        raise errors[0]
    wires = list(sdk_role(run_dir, "# Hypothesis Verification Agent"))
    calls = events(result, "verification_action_result")
    assert len(wires) == CAP
    print(
        "ACTIONS",
        slot,
        horizon,
        [(x["action_kind"], x["outcome"], x["reason_codes"]) for x in calls],
    )
    assert [x["action_kind"] for x in calls][:5] == [
        "LOAD_SKILL",
        "INSPECT_EVIDENCE",
        "SUBMIT_CLAIMS",
        "SUBMIT_CLAIMS",
        "READ_CLI",
    ]
    assert [x["outcome"] for x in calls[:5]] == [
        "EXECUTED",
        "REUSED",
        "COMMITTED",
        "COMMITTED",
        "EXECUTED",
    ]
    [learned] = [x for x in events(result, "skill_loaded") if x["skill_id"] == SKILL]
    assert learned["status"] == "LOADED" and learned["knowledge_projection"]
    assert SKILL in encoded(wires[1][0]).decode()
    assert "LOADED" in encoded(wires[1][0]).decode()
    content = learned["knowledge_projection"]["slice"]["content"]
    [presented] = wires[1][1]["context"]["knowledge_slices"]
    assert len(content) > 100 and presented["content"] == content
    for wire, _ in wires[1:]:
        for i, message in enumerate(wire["messages"]):
            if message["role"] == "assistant":
                ids = [x["id"] for x in message["tool_calls"]]
                assert [
                    x["tool_call_id"] for x in wire["messages"][i + 1 : i + 1 + len(ids)]
                ] == ids
    assert json.loads(wires[1][0]["messages"][2]["content"])["status"] == "EXECUTED"
    initial, initial_user = wires[0]
    initial_refs = {w["evidence_ref"] for w in material_ranges(initial_user)}
    assert len(initial_refs) == 2
    assert [m["role"] for m in initial["messages"]] == ["system", "user"]
    assert "verification_read_admitted" in {x["kind"] for x in result.diagnosis_trace}
    read = next(x for x in calls if x["action_kind"] == "READ_CLI")
    assert read["resources"]["NETWORK_READ"] == 1
    [assignment] = events(result, "verification_assignment")
    index = stored_material(store, result.case_id)
    assert {index[ref] for ref in initial_refs} <= {
        x["evidence_ref"]
        for x in events(result, "evidence_window_delivered")
        if x["actor"] == assignment["assignment_ref"]
    }
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        observations = tx.observations(result.case_id)
        reports = [
            committed_report(tx, result.case_id, item["payload"]).model_dump(mode="json")
            if item["payload"].get("report_ref") else item["payload"]
            for item in journal if item["kind"] == "verification_report"
        ]
    owned = [
        CognitionCommit.model_validate(x["payload"])
        for x in journal
        if x["kind"] == "cognition_committed"
        and x["payload"]["producer"].get("assignment_ref") == assignment["assignment_ref"]
    ]
    assert sum(len(c.claims) for c in owned) == (3 if horizon else 2)
    assert any(c.relations for c in owned)
    assert len(observations) == 3
    print(
        "REPORT",
        slot,
        horizon,
        [(x.get("conclusion"), x.get("agent_reported"), x.get("stop_reason")) for x in reports],
        dict(blocked),
    )
    if horizon:
        assert blocked["external_horizon"] == 1
        assert not any(x.get("agent_reported") for x in reports)
    else:
        assert not blocked
        [persisted] = [x for x in reports if x["agent_reported"]]
        assert persisted["conclusion"] == expected and persisted["coverage"] == "FULL_MECHANISM"
        assert persisted["assignment_ref"] == assignment["assignment_ref"]
        [delivery] = events(result, "verification_report_delivered")
        assert delivery["report_ref"] == persisted["report_ref"]
    records = [json.loads(x.read_bytes()) for x in sorted((run_dir / "sdk").glob("*-request.json"))]
    sizes = [x["body_bytes"] for x in records if x.get("components", {}).get("role") == "hva"]
    print(
        "WIRE",
        slot,
        horizon,
        sizes,
        sha256(initial["messages"][0]["content"].encode()).hexdigest(),
        runtime_source_identity()["package_sha256"],
    )
    assert len(sizes) == CAP and max(sizes) < 130000
    print("FIXTURE", slot, fixture.fingerprint())
