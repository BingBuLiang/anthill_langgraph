"""P05.1 regressions through provider-native SDK calls and the SQLite Case journal."""

import json

import pytest
from fixtures.route_evidence import RECEIVED_RAW
from test_runtime_p01 import READ_ROUTE, SCOPING, completion, events, run_case, tools_reply
from test_runtime_p05 import PEER_TARGET, _goal, _hypothesis, _read_peer

from gda_fixtures import verifier_evidence_feedback

from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

CONFIG_READ = {
    "device": "CE",
    "operation": "READ_DEVICE_CONFIG",
    "args": {"section": "bgp"},
    "purpose": "Identify the applicable BGP configuration.",
}


def inspect(ref):
    return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": ref}})


@pytest.mark.parametrize("second", ["config", "outside", "outside_device", "undelivered", "reuse"])
async def test_report_scope_delivery_and_cross_assignment_reuse(tmp_path, monkeypatch, second):
    gda = hva = 0
    refs = {}
    different_device = second == "outside_device"
    peer_target = {**PEER_TARGET, "device": "ISP"} if different_device else PEER_TARGET
    outside = second in {"outside", "outside_device"}

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(
                content=(
                    {**SCOPING, "seed_hints": ["CE", "ISP"]}
                    if different_device
                    else SCOPING
                )
            )
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if not messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            gda += 1
            if gda == 1:
                return _hypothesis()
            if gda == 2:
                return _goal(peer_target)
            if gda == 3:
                report = payload["feedback"]
                refs["prior_report"] = report["report_ref"]
                assert report["material_refs"] == [refs["projection"]]
                return tools_reply(
                    "verify_open",
                    {
                        "goal": {
                            "mode": "premise",
                            "question": (
                                "Do local facts distinguish a binding from route membership?"
                            ),
                            "related_hypotheses": ["H"],
                        },
                        "conclusion_scope": "Local evidence relevant to the mechanism",
                        "targets": [
                            PEER_TARGET
                            if second == "reuse"
                            else {
                                **PEER_TARGET,
                                "peer": None,
                                "table": "loc_rib",
                            }
                        ],
                    },
                )
            return tools_reply("abstain", {"reason": "Causal contribution remains open."})

        hva += 1
        pack = payload["context"]
        match hva:
            case 1:
                return _read_peer(peer_target)
            case 2:
                [source] = pack["evidence_summary"]
                return inspect(source["evidence_id"])
            case 3:
                projection = verifier_evidence_feedback(payload, messages)["normalized_evidence"]
                refs["projection"] = projection["evidence_id"]
                return tools_reply("submit_claims", {"claims": [{
                    "ref": "local:peer", "statement": "The prefix is advertised on this peer view.",
                    "status": "PROVISIONAL", "basis_refs": [refs["projection"]],
                    "rationale": "The delivered projection shows the selected prefix.",
                }]})
            case 4:
                [claim] = [row for row in pack["cognition_graph"]["nodes"] if row["kind"] == "claim"]
                return tools_reply("report", {
                    "status": "PROVISIONAL", "basis_refs": [claim["ref"]],
                    "rationale": "The peer view establishes advertisement of the prefix.",
                })
            case 5:
                options = pack["evidence_access_options"]
                assert refs["projection"] not in options.get("delivered_evidence_refs", [])
                if second == "reuse":
                    return inspect(refs["projection"])
                context = json.dumps(pack)
                refs["foreign_graph_refs"] = [
                    ref for ref in (refs["projection"], refs["prior_report"]) if ref in context
                ]
                assert not refs["foreign_graph_refs"]
                return tools_reply("read_network", CONFIG_READ)
            case 6:
                if second == "reuse":
                    projection = verifier_evidence_feedback(payload, messages)["normalized_evidence"]
                    assert projection["evidence_id"] == refs["projection"]
                    return tools_reply("submit_claims", {"claims": [
                        {"ref": f"local:{kind}", "statement": statement, "status": "PROVISIONAL",
                         "basis_refs": [refs["projection"]], "rationale": "The delivered peer view supplies the property."}
                        for kind, statement in (
                            ("route", "The peer view contains the route."),
                            ("path", "The peer view shows an advertised path."),
                        )
                    ]})
                [source] = [
                    row for row in pack["evidence_summary"] if row["fact"]["kind"] == "raw_cli"
                ]
                refs["config"] = source["evidence_id"]
                assert refs["config"] not in pack["evidence_access_options"].get(
                    "delivered_evidence_refs",
                    [],
                )
                if second == "undelivered":
                    return tools_reply(
                        "inspect_evidence",
                        {"request": {"operation": "list_observations"}},
                    )
                return inspect(refs["config"])
            case 7:
                assert payload["available_tools"] == ["report"]
                if second == "reuse":
                    delivered = pack["evidence_access_options"]["delivered_evidence_refs"]
                    assert refs["projection"] in delivered
                    claims = [row["ref"] for row in pack["cognition_graph"]["nodes"] if row["kind"] == "claim"]
                    assert len(claims) == 2
                    return tools_reply("report", {
                        "status": "PROVISIONAL", "basis_refs": claims,
                        "rationale": "Both local properties are grounded in the peer view.",
                    })
                feedback = verifier_evidence_feedback(payload, messages)
                if second == "undelivered":
                    assert not feedback.get("windows")
                window = next((row for row in payload.get("evidence_working_set", ()) if "deny 5" in row["text"]), None)
                if second != "undelivered":
                    assert window is not None
                ref = refs["projection"] if outside else refs["config"]
                if second == "config":
                    ref = "receipt:" + window["receipt_id"]
                return tools_reply("report", {
                    "status": "PROVISIONAL", "basis_refs": [ref],
                    "rationale": "The local policy contains a deny entry.",
                })
        pytest.fail(f"Unexpected verifier call {hva}")

    raw = RECEIVED_RAW.replace(b"receivedRoutes", b"advertisedRoutes")
    result, store = await run_case(
        tmp_path,
        monkeypatch,
        provider,
        peer_view=raw,
        quotas={BudgetResource.LLM_CALL: 13},
        devices=("CE", "ISP") if different_device else ("CE",),
    )
    assert not refs.get("foreign_graph_refs")
    assert (gda, hva) == (4, 7), result.diagnosis_trace[-10:]
    assert result.status is CaseStatus.ABSTAINED
    first, final = events(result, "verification_report")
    first_id = first["assignment_ref"]
    final_id = final["assignment_ref"]
    assert first_id != final_id
    assert len(first["claims"]) == 1
    recovered = recover_diagnosis_trace(store, result.case_id)
    reports = [row["report"] for row in recovered["verification_tasks"]]
    assert not recovered["budgets"]["VERIFICATION"]["pending_leases"]
    assert [report["assignment_ref"] for report in reports] == [first_id, final_id]
    if outside or second == "undelivered":
        assert final["stop_reason"] == "BUDGET_EXCEEDED"
        assert not final["agent_reported"]
        [issue] = final["report_issues"]
        assert issue["code"] == ("EVIDENCE_OUTSIDE_SCOPE" if outside else "EVIDENCE_NOT_DELIVERED")
        assert issue["invalid_refs"] == [refs["projection"] if outside else refs["config"]]
        assert issue["field"] == "basis_refs"
        assert reports[-1]["report_issues"] == [issue]
        assert issue["code"] in events(result, "verification_action_result")[-1]["reason_codes"]
        assert not final.get("report_ref")
    else:
        assert final["conclusion"] == "PROVISIONAL"
        assert len(final.get("claims", ())) == (2 if second == "reuse" else 0)
        assert final["material"] == reports[-1]["material"]
    deliveries = events(result, "evidence_projection_delivered")
    expected_actors = [first_id, final_id] if second == "reuse" else [first_id]
    assert [(row["actor"], row["evidence_id"]) for row in deliveries] == [
        (actor, refs["projection"]) for actor in expected_actors
    ]
    with store.transaction(write=False) as tx:
        records = tx.evidence(result.case_id)
        assert sum(row.evidence_id == refs["projection"] for row in records) == 1


@pytest.mark.parametrize("role", ["general", "verifier"])
@pytest.mark.parametrize(
    "variant",
    [
        "strict",
        "accepted",
        "first_denied",
        "bad_args",
        "bad_selector",
        "duplicate_id",
        "empty_id",
        "unexposed",
        "business_write",
        "delegate",
        "terminal",
        "retain",
    ],
)
async def test_first_action_batch_sdk_pairing_and_resources(tmp_path, monkeypatch, role, variant):
    gda = hva = 0
    selected = CONFIG_READ if variant != "first_denied" else {**CONFIG_READ, "device": "ISP"}

    def batch():
        if variant in {"duplicate_id", "empty_id"}:
            return completion(
                calls=[
                    {
                        "id": ident,
                        "type": "function",
                        "function": {
                            "name": "read_network",
                            "arguments": json.dumps(CONFIG_READ),
                        },
                    }
                    for ident in ("call-0", "call-0" if variant == "duplicate_id" else "")
                ]
            )
        second = {
            "bad_args": ("read_network", {**READ_ROUTE, "unset_field": 1}),
            "bad_selector": ("read_network", {**READ_ROUTE, "args": {"prefix": []}}),
            "unexposed": ("unknown_read", {}),
            "business_write": ("submit_verification_update", {"assessments": [{}]})
            if role == "verifier"
            else ("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:h", "mechanism": "An unverified cause", "rationale": "Fixture",
            }]}),
            "delegate": ("request_discovery" if role == "verifier" else "verify_open", {}),
            "terminal": (("report", {"status": None, "rationale": "Stop."}) if role == "verifier"
                         else ("abstain", {"reason": "Stop."})),
            "retain": (
                "inspect_evidence",
                {
                    "request": {
                        "operation": "retain",
                        "receipt_id": "receipt:1",
                    }
                },
            ),
        }.get(variant, ("inspect_evidence", {"request": {"operation": "list_observations"}}))
        others = [second, ("read_network", CONFIG_READ if role == "verifier" else READ_ROUTE)] if variant == "accepted" else [second]
        return tools_reply("read_network", selected, *others)

    def assert_exchange(messages):
        tool_messages = [message for message in messages if message["role"] == "tool"]
        if variant in {"duplicate_id", "empty_id"}:
            assert not tool_messages
            return
        ids = ["call-0", "call-1", "call-2"] if variant == "accepted" else ["call-0", "call-1"]
        assert [row["tool_call_id"] for row in tool_messages] == ids
        first, *rest = [json.loads(row["content"]) for row in tool_messages]
        if role == "verifier":
            if variant in {"accepted", "strict"}:
                assert first["status"] == "EXECUTED"
                assert rest[0]["status"] == "EXECUTED"
                if variant == "accepted":
                    assert rest[1]["status"] == "REUSED"
            else:
                code = {
                    "first_denied": "VERIFICATION_BATCH_READ_NOT_AUTHORIZED",
                    "bad_args": "INVALID_TOOL_ARGUMENTS", "bad_selector": "INVALID_TOOL_ARGUMENTS",
                    "unexposed": "TOOL_NOT_EXPOSED", "business_write": "INVALID_TOOL_ARGUMENTS",
                    "delegate": "INVALID_TOOL_ARGUMENTS", "terminal": "INVALID_VERIFICATION_BATCH",
                    "retain": "INVALID_TOOL_ARGUMENTS",
                }[variant]
                assert all(row["status"] == "REJECTED" and row["code"] == code
                           for row in [first, *rest])
            return
        if variant in {"accepted", "first_denied"}:
            for skipped in rest:
                assert skipped["status"] == "SKIPPED" and skipped["executed"] is False
                assert skipped["code"] == "FIRST_ACTION_ONLY"
            assert first["status"].upper() == (
                "REJECTED"
                if variant == "first_denied"
                else "EXECUTED"
                if role == "verifier"
                else "ADMITTED"
            )
        else:
            [rejected] = rest
            assert [first["status"], rejected["status"]] == ["REJECTED", "REJECTED"]
            expected = {
                "bad_args": "INVALID_TOOL_ARGUMENTS",
                "bad_selector": "INVALID_TOOL_ARGUMENTS",
                "unexposed": "TOOL_NOT_EXPOSED",
                "retain": "INVALID_TOOL_ARGUMENTS",
            }.get(variant, "SINGLE_ACTION_REQUIRED")
            assert first["code"] == rejected["code"] == expected

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            assert "parallel_tool_calls" not in wire
            hva += 1
            if hva == 1:
                return batch()
            assert_exchange(messages)
            return tools_reply("report", {"status": None, "rationale": "Return the bounded result."})
        if variant == "strict":
            assert wire["parallel_tool_calls"] is False
        else:
            assert "parallel_tool_calls" not in wire
        gda += 1
        if role == "general":
            if gda == 1:
                return batch()
            assert_exchange(messages)
        elif gda == 1:
            return _hypothesis()
        elif gda == 2:
            return _goal()
        return tools_reply("abstain", {"reason": "There is no supported full diagnosis."})

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        provider,
        first_action_batch=variant != "strict",
        base_url="https://api.openai.com/v1",
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    assert (gda, hva) == ((2, 0) if role == "general" else (3, 2))
    batches = [row for row in events(result, "native_tool_batch")
               if row["role"] == f"diagnosis.{role}" and
               (role != "verifier" or len(row.get("results", ())) > 1)]
    if role == "verifier":
        assert len(batches) == int(variant in {"accepted", "strict"})
    elif variant in {"accepted", "first_denied"}:
        [row] = batches
        assert row["role"] == f"diagnosis.{role}"
        assert row["selected_call_id"] == "call-0"
        expected = ["call-1", "call-2"] if variant == "accepted" else ["call-1"]
        assert [item["call_id"] for item in row["skipped"]] == expected
    else:
        assert not batches
    assert len(events(result, "evidence_access")) == int(
        role == "verifier" and variant in {"accepted", "strict"}
    )
    recovered = recover_diagnosis_trace(store, result.case_id)
    budget = recovered["budgets"]["VERIFICATION"]
    assert budget["used"]["LLM_CALL"] == 1 + gda + hva
    assert budget["used"].get("NETWORK_READ", 0) == int(
        variant == "accepted" or role == "verifier" and variant == "strict"
    )
    assert not budget["pending_leases"]


@pytest.mark.parametrize("role", ["general", "verifier"])
@pytest.mark.parametrize("variant", ["cli_first", "skill_first", "cli_denied", "bad_cli", "bad_skill", "strict"])
async def test_cli_skill_first_action_batches(tmp_path, monkeypatch, role, variant):
    gda = hva = 0
    exchange = []
    cli = {"request": {"device": "CE", "command": "show ip ospf neighbor json", "purpose": "Inspect neighbors"}}
    skill = {"query": "ospf", "purpose": "Find relevant guidance"}
    if variant == "cli_denied":
        cli["request"]["command"] = "configure terminal"
    if variant == "bad_cli":
        cli["request"].pop("command")
    if variant == "bad_skill":
        skill.pop("query")
    first, second = (("load_skill", skill), ("read_cli", cli)) if variant in {
        "skill_first", "bad_cli"
    } else (("read_cli", cli), ("load_skill", skill))

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        verifier = messages[0]["content"].startswith("# Hypothesis Verification Agent")
        if verifier:
            hva += 1
            step = hva
        else:
            gda += 1
            step = gda
        if (role == "verifier") == verifier:
            if step == 1:
                return tools_reply(*first, second, ("read_network", READ_ROUTE))
            results = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            exchange.extend(results)
            if verifier:
                return tools_reply("report", {"status": None, "rationale": "Stop."})
            return tools_reply("abstain", {"reason": "Stop."})
        if gda == 1:
            return _hypothesis()
        if gda == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Is the route advertised to the selected peer?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [PEER_TARGET],
                    "cli_reads": [{"device": "CE", "command": "show ip ospf neighbor json"}],
                },
            )
        return tools_reply("abstain", {"reason": "Stop."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, first_action_batch=variant != "strict",
        base_url="https://api.openai.com/v1",
    )
    assert result.status is CaseStatus.ABSTAINED, (result.rendered_answer, result.diagnosis_trace[-10:])
    batches = [row for row in events(result, "native_tool_batch")
               if row["role"] == f"diagnosis.{role}" and
               (role != "verifier" or len(row.get("results", ())) > 1)]
    if role == "verifier":
        assert not batches
    elif variant in {"cli_first", "skill_first", "cli_denied"}:
        [batch] = batches
        assert batch["role"] == f"diagnosis.{role}"
        assert [row["call_id"] for row in batch["skipped"]] == ["call-1", "call-2"]
    else:
        assert not batches
    recovered = recover_diagnosis_trace(store, result.case_id)
    budget = recovered["budgets"]["VERIFICATION"]
    assert len(exchange) == 3
    if role == "verifier":
        code = "INVALID_TOOL_ARGUMENTS" if variant in {"bad_cli", "bad_skill"} else "INVALID_VERIFICATION_BATCH"
        assert all(row["status"] == "REJECTED" and row["code"] == code for row in exchange)
    elif variant in {"bad_cli", "bad_skill", "strict"}:
        code = "SINGLE_ACTION_REQUIRED" if variant == "strict" else "INVALID_TOOL_ARGUMENTS"
        assert all(row["status"] == "REJECTED" and row["code"] == code for row in exchange)
    else:
        assert all(row["status"] == "SKIPPED" and row["code"] == "FIRST_ACTION_ONLY"
                   and row["executed"] is False for row in exchange[1:])
        assert exchange[0]["status"].upper() == (
            "REJECTED" if variant == "cli_denied"
            else "EXECUTED" if role == "verifier" else "ADMITTED"
        ), exchange[0]
    assert budget["used"].get("NETWORK_READ", 0) == int(role == "general" and variant == "cli_first")
    assert not budget["pending_leases"]


async def test_rivals_are_atomic_and_correction_lists_legal_refs(tmp_path, monkeypatch):
    gda = 0

    def provider(request):
        nonlocal gda
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        gda += 1
        payload = json.loads(wire["messages"][-1]["content"])
        if gda == 1:
            return _hypothesis()
        first = {
            "ref": "local:H1",
            "mechanism": "A local policy filters the route",
            "rationale": "The local route is missing",
        }
        second = {
            "ref": "local:H2",
            "mechanism": "A remote policy filters the route",
            "rationale": "The route may be missing upstream",
        }
        if gda == 2:
            return tools_reply(
                "submit_reasoning_update",
                {
                    "hypotheses": [
                        first,
                        {
                            **second,
                            "rivals": ["UNKNOWN"],
                        },
                    ]
                },
            )
        if gda == 3:
            issue = payload["admission_feedback"]
            assert issue["code"] == "INVALID_HYPOTHESIS_RIVALS"
            assert issue["field_path"] == "hypotheses[1].rivals"
            assert issue["invalid_refs"] == ["UNKNOWN"]
            assert issue["available_rival_refs"] == ["H", "H1"]
            assert payload["committed_hypothesis_refs"] == ["H"]
            return tools_reply(
                "submit_reasoning_update",
                {
                    "hypotheses": [
                        {**first, "rivals": ["local:H2", "H"]},
                        second,
                    ]
                },
            )
        assert payload["committed_hypothesis_refs"] == ["H", "H1", "H2"]
        return tools_reply("abstain", {"reason": "Evidence is incomplete."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    assert gda == 4
    [rejected] = events(result, "diagnosis_turn_rejected")
    assert rejected["admission_issue"]["invalid_refs"] == ["UNKNOWN"]
    accepted = events(result, "diagnosis_turn")
    batches = [row["hypotheses"] for row in accepted if row.get("hypotheses")]
    assert [[hyp["ref"] for hyp in batch] for batch in batches] == [["H"], ["H1", "H2"]]
    projected = {row.ref: row for row in result.context_pack.epistemic_state.hypotheses}
    assert projected["H"].alternative_to == ("H1",)
    assert projected["H1"].alternative_to == ("H2",)
    with store.transaction(write=False) as tx:
        persisted = tx.diagnosis_events(result.case_id)
    assert sum(row.get("kind") == "diagnosis_turn_rejected" for row in persisted) == 1
    assert [
        row["payload"]["hypotheses"]
        for row in persisted
        if row["kind"] == "diagnosis_turn" and row["payload"]["hypotheses"]
    ] == batches
