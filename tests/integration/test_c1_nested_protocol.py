import json
import socket
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import pytest
import test_runtime_p01 as runtime_fixture
from anthill.case.application import VerificationCaseApplication
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.contracts.scopes import InvestigationTarget
from test_p3_s5_verification import working_windows
from test_r1_multihop_integration import COMMAND, SEED, TRANSIT, _environment, _observe
from test_realignment_p2_native_history import ABSTAIN, SEED_RAW, _user_field, native_units
from test_runtime_p01 import completion, events, run_case, tools_reply

MARKER = "The standby perimeter uses policy code TEST-006-Z; no source was supplied for this note."
GOAL = "Which attachment serves the authorized transit?"
ENV_MARKER = "Observed synthetic transit attachment."

@pytest.mark.parametrize("restricted_parent,missing_child_proof,mode", [
    (False, False, "normal"), (True, False, "normal"), (False, True, "normal"),
    (False, False, "no_decision"), (False, False, "research"),
    (False, False, "one_decision"), (False, False, "provider_zero"),
    (False, False, "expires_after_dispatch"),
])
async def test_nested_last_round_and_scoped_free_text(tmp_path, monkeypatch, restricted_parent, missing_child_proof, mode):
    round_limit = 1 if mode in {"no_decision", "research"} else 3
    out = tmp_path / "wire"
    out.mkdir(exist_ok=False)
    (out / "path.txt").write_text(str(tmp_path))
    def offline(*a, **kw):
        raise AssertionError("external DNS/network forbidden")
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    raw = "Synthetic authorized transit interface is up.\n"
    device = TRANSIT[0]
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: SEED_RAW, device: raw}))
    expired = False
    class FixtureApp(VerificationCaseApplication):
        def __init__(self, **kwargs):
            super().__init__(max_rounds=round_limit, verification_research=mode == "research", **kwargs)

    from anthill.case import application

    issue = application.open_verification

    def grant(case, scope, goal, targets, budget, **kwargs):
        if restricted_parent:
            target = InvestigationTarget(device=device)
            scope = scope.model_copy(update={
                "observation_targets": frozenset({device}),
                "fault_search_targets": scope.fault_search_targets & {device},
                "targets": (target,),
            })
            targets = (target,)
        assignment, host = issue(case, scope, goal, targets, budget, **kwargs)
        if mode == "expires_after_dispatch":
            expires = assignment.expires_at
            host.now = lambda: expires + timedelta(seconds=1) if expired else datetime.now(UTC)
        return assignment, host

    monkeypatch.setattr(application, "open_verification", grant)
    denied = SEED if restricted_parent else "UNAUTHORIZED"
    allowed = {device} if restricted_parent else {SEED, device}
    monkeypatch.setattr(runtime_fixture, "VerificationCaseApplication", FixtureApp)
    original_append = DiagnosisTrace.append
    def append(self, kind, payload, **kwargs):
        if missing_child_proof and kind == "scoping_result" and payload.get("parent_assignment_ref"):
            assert kwargs.pop("communication_sources", None) is not None
        return original_append(self, kind, payload, **kwargs)
    monkeypatch.setattr(DiagnosisTrace, "append", append)
    wires = defaultdict(list)
    if mode in {"one_decision", "provider_zero"}:
        def role_limit(self, role):
            if role != "diagnosis.verifier":
                return None
            return (
                max(0, 2 if not wires["hva"] else 1)
                if mode == "provider_zero"
                else max(0, 3 - len(wires["hva"]) - len(wires["directed"]))
            )
        monkeypatch.setattr(runtime_fixture.OpenAIStructuredModel, "role_call_limit", role_limit, raising=False)
    order = []
    errors = []

    def handler(req):
        nonlocal expired
        b = bytes(req.content)
        w = json.loads(b)
        if "tools" not in w:
            return completion(content={"goal": {"symptoms": [{"symptom_id": "s1",
                "description": "The endpoint cannot reach the service.", "object_hints": [SEED]}]}, "seed_hints": [SEED]})
        msgs = w["messages"]
        payload = json.loads(msgs[-1]["content"])
        header = msgs[0]["content"].splitlines()[0]
        if header == "# Scoping Agent":
            role = "initial" if _user_field(msgs,payload,"mode") == "INITIAL_SCOPE" else "directed"
        else:
            role = "hva" if header.startswith("# Hypothesis Verification Agent") else "gda"
        order.append(role); wires[role].append(w); i = len(wires[role])
        (out/f"sdk-{len(order):02}-{role}.json").write_bytes(b)
        if role == "initial":
            return tools_reply(*_observe(SEED)) if i == 1 and not restricted_parent else tools_reply("handoff", {"handoff_readiness":"PARTIAL"})
        if role == "directed":
            if mode == "expires_after_dispatch":
                assert i == 1
                expired = True
                return tools_reply("report", {"answer_status": "PARTIAL", "limitations": ["Not committed."]})
            if mode == "one_decision":
                assert {tool["function"]["name"] for tool in w["tools"]} == {"report"}
                return tools_reply("report", {"answer_status": "PARTIAL", "limitations": ["No acquisition window."]})
            assert payload["scoping_request"]["question"] == GOAL
            assert set(payload["context_pack"]["authorized_investigation"]["network_read_operations_by_device"]) == allowed
            assert denied not in payload["scoping_request"]["focus_devices"]
            if i == 1:
                return tools_reply(*_observe(denied))
            if i == 2:
                assert "DISCOVER_DEVICE_NOT_AUTHORIZED" in json.dumps(w)
                return tools_reply(*_observe(device))
            visible = working_windows(payload, COMMAND)
            assert {w["device"] for w in visible} <= allowed
            [own] = [w for w in visible if w["device"] == device]
            return tools_reply("report", {
                "answer_status":"PARTIAL", "limitations":[MARKER],
                "network_context":[{"statement":ENV_MARKER, "epistemic_status":"OBSERVED",
                                    "source_refs":[own["evidence_ref"]]}],
            })
        if role == "hva":
            if i == 2 and mode in {"one_decision", "provider_zero"}:
                assert {tool["function"]["name"] for tool in w["tools"]} == {"report"}
                return tools_reply("report", {"status": "UNDETERMINED", "rationale": "No material establishes the condition."})
            if i == 1:
                return tools_reply("request_discovery", {
                    "question": GOAL, "purpose": "Check the observed local dependency.",
                    "focus_devices": [denied]})
            own = [row for row in working_windows(payload, COMMAND) if row["device"] == device]
            if not own:
                if i == 2:
                    return tools_reply(*_observe(device))
                return tools_reply("report",{"status":"UNDETERMINED","rationale":"The observed source is not independently delivered."})
            return tools_reply("report", {
                "status": "PROVISIONAL", "rationale":"The observed attachment does not establish the full mechanism.",
                "basis_refs": [own[0]["evidence_ref"]], "unresolved":["Whether the path carries the affected flow."]})
        if i == 1:
            return tools_reply("hypothesize", {"hypotheses":[{"mechanism":"The transit attachment may block the service.",
                "rationale":"Independently check the local attachment.", "fault_targets":[device]}]})
        if i == 2:
            [h] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify", {"question":"Does the local attachment block the service?",
                "rationale":"Distinguish local attachment from wider path.","coverage":"full_mechanism",
                "purpose":"confirm","target_hypotheses":[h["version_ref"]],"focus_devices":[device]})
        return tools_reply("respond",ABSTAIN)

    def run(req):
        try:
            return handler(req)
        except Exception as exc:
            errors.append(exc)
            raise
    result, store = await run_case(tmp_path, monkeypatch, run, devices=(SEED,device), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_reads=2,max_calls=4,case_reserve=()),
        quotas={BudgetResource.LLM_CALL:36, BudgetResource.EVIDENCE_ACCESS:30, BudgetResource.ARCHIVE_SCAN_BYTES:8*1024*1024}, first_action_batch=True)
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    with store.transaction(write=False) as tx:
        rows = tx.diagnosis_events(result.case_id)
        scoping = tx.scoping_results(result.case_id)
        _,ledger = tx.budget(result.case_id,"VERIFICATION")
    kinds = ("verification_requested","verification_assignment","verification_started","scoping_started","scoping_result",
             "verification_action_result","verification_report","verification_report_available","verification_report_delivered",
             "evidence_window_delivered")
    timeline = [{"kind":row["kind"],"payload":row["payload"]} for row in rows if row["kind"] in kinds]
    (out/"facts.json").write_text(json.dumps({"order":order,"timeline":timeline,
        "scoping":[row.model_dump(mode="json") for row in scoping],
        "used":{k.value:v for k,v in ledger.used.items()}},ensure_ascii=False,indent=2))
    if mode == "expires_after_dispatch":
        assert expired and len(wires["directed"]) == 1 and len(wires["hva"]) == 1
        assert not any(row.communication_ref for row in scoping if row.parent_assignment_ref)
        assert not events(result, "scoping_report_delivered")
        assert not events(result, "verification_report_delivered")
        assert "ASSIGNMENT_INACTIVE" in json.dumps(result.diagnosis_trace)
        return
    if mode in {"one_decision", "provider_zero"}:
        assert len(wires["hva"]) == 2 and len(wires["gda"]) == 3
        assert len(wires["directed"]) == int(mode == "one_decision")
        assert len(events(result, "verification_report_delivered")) == 1
        if mode == "one_decision":
            assert any("discovery_report" in item for _, tools in native_units(wires["hva"][-1]["messages"])
                       for item in tools)
        else:
            assert "DISCOVER_PARENT_DECISION_UNAVAILABLE" in json.dumps(wires["hva"][-1])
        return
    if mode == "no_decision":
        assert len(wires["hva"]) == 1 and not wires["directed"]
        assert not [row for row in scoping if row.parent_assignment_ref]
        assert not events(result, "verification_report_delivered")
        [rejected] = events(result, "verification_action_result")
        assert "DISCOVER_PARENT_DECISION_UNAVAILABLE" in rejected["reason_codes"]
        assert not events(result, "verification_report")
        [stopped] = events(result, "verification_interrupted")
        assert stopped["primitive"] == "STATUS" and stopped["stop_reason"] == "ROUND_LIMIT"
        return
    assert len(wires["directed"]) == 3 and len(wires["gda"]) == 3
    assert all(MARKER not in json.dumps(wire) for wire in wires["gda"])
    [child] = [row for row in scoping if row.parent_assignment_ref]
    assert child.outcome == "PARTIAL" and child.communication_ref and child.request_ref
    [vr] = events(result,"verification_report")
    assert len(wires["hva"]) >= 2
    assert vr["agent_reported"] and vr["report_ref"]
    hva_after = wires["hva"][1]
    assert MARKER in json.dumps(hva_after)
    assert any(tool.get("discovery_report",{}).get("message_id") == child.communication_ref
               for _,tools in native_units(hva_after["messages"]) for tool in tools)
    if missing_child_proof:
        feedback = json.loads(wires["gda"][-1]["messages"][-1]["content"])["feedback"]
        assert feedback["stop_reason"] == "VERIFICATION_REPORT_DISCLOSURE_UNPROVEN"
        assert "report_ref" not in feedback
        assert not events(result, "verification_report_delivered")
    else:
        assert len(events(result, "verification_report_delivered")) == 1
    [formal] = [row for row in rows if row["kind"] == "verification_report"]
    deps = formal["epistemic_commit"]["communication_sources"]["communications"]
    assert child.communication_ref in deps
    [upstream] = [row for row in rows if row["kind"] == "scoping_result"
                  and row["payload"].get("communication_ref") == child.communication_ref]
    if missing_child_proof:
        assert "communication_sources" not in upstream
    else:
        assert child.request_ref in upstream["communication_sources"]["communications"]

    if mode == "research":
        [grant] = events(result, "verification_assignment")
        local = next(row["limit"] for row in grant["budget"]["quotas"] if row["resource"] == "LLM_CALL")
        assert local > 36 * 2 // 3, "Research uses a real Case lease, not the old ratio"
        assert len(wires["hva"]) > round_limit
        lease = grant["budget"]["lease_ref"]
        spent = ledger.completed[lease][BudgetResource.LLM_CALL]
        assert spent == len(wires["hva"]) + len(wires["directed"])
        assert ledger.used[BudgetResource.LLM_CALL] <= ledger.limits[BudgetResource.LLM_CALL]
