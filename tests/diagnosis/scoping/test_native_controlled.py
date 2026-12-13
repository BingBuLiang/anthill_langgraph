"""Controlled native Scoping orchestration without GDA/HVA or live network."""
import json
from datetime import UTC, datetime

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.session import RoleSession
from anthill.knowledge.skills import SkillRegistry, SkillSessionState
from anthill.workbench.projection import material_ranges
from anthill.workbench.working_set import WorkingSet
from anthill.host.budget import BudgetLedger
from anthill.workbench.scoping import scoping_model_input
from anthill.host.scoping_execution import (
    investigate_structure,
)
from anthill.case.records import DiagnosisGoal
from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs, EpochMatch
from anthill.workbench.views import (
    ContextPack,
    EvidenceSummary,
    PackScope,
    PackTaskConstraints,
    PackTopology,
)
from anthill.evidence.status import CoverageCompleteness, EvidenceOrigin, NegativeProofStatus
from anthill.host.resources import BudgetResource
from anthill.evidence.records import Coverage, VersionAnchor
from anthill.host.scopes import ScopeReadiness
from anthill.communication.messages import ScopingRequestPayload
from anthill.agents.scoping.agent import ModelScopingAgent

OP = "READ_BGP_PEER_STATUS"
READ = {"device": "CE", "operation": OP, "scope": {"vrf": "default", "afi_safi": "ipv4"}, "purpose": "Inspect peer"}


def context(*, evidence=False, operations=None):
    summary = ()
    if evidence:
        summary = (EvidenceSummary(
            evidence_id="ev:existing", observation_id="obs:existing", subject_key="CE:bgp",
            origin=EvidenceOrigin.OBSERVED_STATE,
            coverage=Coverage(domain="CE:bgp", completeness=CoverageCompleteness.PARTIAL,
                              negative_proof=NegativeProofStatus.UNKNOWN),
            version=VersionAnchor(config_epoch="config:1", state_epoch="state:1", observed_at=datetime(2026, 1, 1, tzinfo=UTC)),
            epoch_match=EpochMatch.MATCH, active=True, parser_version="test", semantic_model_version="test",
            fact={"peers": [{"peer": "192.0.2.2", "state": "Established"}]},
        ),)
    return ContextPack(
        case_id="case:controlled", diagnosis_goal=DiagnosisGoal.single_symptom("route unavailable"),
        task_constraints=PackTaskConstraints(revision=0, readable_devices=("CE",), denied_read_devices=("ISP",),
            excluded_fault_targets=(), allowed_operations=(OP,), denied_operations=()),
        investigation_scope=PackScope(scope_id="scope:1", revision=0, readiness=ScopeReadiness.READY,
            readiness_detail="", observation_targets=("CE",), fault_search_targets=("CE",),
            frontier_targets=(), protocol_domains=()),
        evidence_summary=summary,
        target_epochs=ContextEpochs(config_epoch="config:1", state_epoch="state:1"),
        topology=PackTopology(),
        available_capabilities=(), budget_stage="VERIFICATION", remaining_budget={},
        authorized_investigation={"network_read_operations_by_device": operations if operations is not None else {"CE": [OP]}},
    )


def test_scoping_view_retains_evidence_and_authorization_without_mutating_host_context():
    pack = context(evidence=True)
    original = pack.model_dump(mode="json", exclude_defaults=True)
    view = scoping_model_input(pack)
    assert view["diagnosis_goal"] == original["diagnosis_goal"]
    assert view["task_constraints"] == {
        key: value for key, value in original["task_constraints"].items()
        if key not in {"revision", "readable_devices", "allowed_operations"}
    }
    assert view["authorized_investigation"] == original["authorized_investigation"]
    assert view["evidence_summary"] == original["evidence_summary"]
    assert "budget_stage" not in view
    assert pack.model_dump(mode="json", exclude_defaults=True) == original


def test_scoping_view_uses_capture_locators_for_edges_with_multiple_sources():
    from anthill.topology.details import TopologyEdgeDetail, TopologySupport

    left, right = (ObjectRef(object_type="INTERFACE", identity={"device": dev, "name": "eth0"})
                   for dev in ("CE", "ISP"))
    edge = TopologyEdgeDetail(
        id="topology:edge:fixture", relation_type="PHYSICAL_LINK",
        source_object=left, target_object=right,
        sources=tuple(TopologySupport(
            edge_ref="topology:edge:fixture", origin=origin, applicability="CURRENT",
            material_refs=(ref,), observation_refs=(f"obs:{ref}",),
        ) for origin, ref in (("AGENT_PROPOSED", "receipt:a"), ("OBSERVATION_DERIVED", "ev:b"))),
    )
    pack = context().model_copy(update={"topology": PackTopology(edges=(edge,))})
    [visible] = scoping_model_input(pack)["topology"]["edges"]
    assert visible == edge.model_dump(mode="json", exclude_defaults=True, exclude={"sources"}) | {
        "source_captures": ["obs:ev:b", "obs:receipt:a"],
        "source_origins": ["AGENT_PROPOSED", "OBSERVATION_DERIVED"],
    }
    assert pack.topology.edges[0].sources == edge.sources


class ScriptedNativeModel:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.rounds = []

    async def propose_tools(self, role, instructions, messages, tools):
        assert role == "diagnosis.scoping"
        self.rounds.append((list(messages), tools))
        name, args = next(self.steps)(messages, tools)
        return {"role": "assistant", "content": None, "tool_calls": [{"id": f"call-{len(self.rounds)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def tool_names(tools):
    return {tool["function"]["name"] for tool in tools}


def invoke(name, args):
    return lambda messages, tools: (name, args)


async def exercise(pack, model, read, *, read_budget=8,
                   read_with_budget=False, ledger=None, max_turns=4, submit=None,
                   check_retry=lambda: None):
    events = []
    request = ScopingRequestPayload(question="Which peer?", purpose="Identify the local peer.")
    async def dispatch(proposal, allow_new):
        if read_with_budget:
            return await read(proposal, allow_new)
        return await read(proposal)

    result = await investigate_structure(
        role_session=RoleSession(), delivered_evidence=set(), skills=SkillSessionState(SkillRegistry({})),
        validate_handoff=lambda *_: None,
        agent=ModelScopingAgent(model, roles=AgentRoleRegistry.from_package()),
        delegation_id="scope:test", goal=None, directed_payload=request, pack=lambda: pack,
        read=dispatch, load_skill=lambda _: "UNAVAILABLE", access=None,
        available=lambda r: (
            max_turns - model.calls if r is BudgetResource.LLM_CALL and isinstance(getattr(model, "calls", None), int)
            else max_turns if r is BudgetResource.LLM_CALL
            else ledger.available(r) if ledger is not None
            else read_budget if r is BudgetResource.NETWORK_READ else 0
        ), seconds=lambda: 30,
        prepare_assertions=submit, check_retry=check_retry, project=scoping_model_input,
        audit=lambda name, data: events.append((name, data)),
    )
    return result, events


@pytest.mark.parametrize("sibling", ["observe", "report"])
async def test_malformed_update_isolates_reads_and_blocks_dependent_end(sibling):
    seen = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            if len(messages) == 1:
                arguments = json.dumps(READ) if sibling == "observe" else "{}"
                return {"role": "assistant", "tool_calls": [
                    {"type": "function", "id": "bad", "function": {
                        "name": "structure_update", "arguments": '{"objects": [],}'}},
                    {"type": "function", "id": "sibling", "function": {
                        "name": sibling, "arguments": arguments}},
                ]}
            payload = json.loads(messages[-1]["content"])
            assert "admission_feedback" not in payload
            bad = next(row for row in messages if row.get("tool_call_id") == "bad")
            assert json.loads(bad["content"])["code"] == "json_invalid"
            return {"role": "assistant", "tool_calls": [
                {"type": "function", "id": "done", "function": {
                    "name": "report", "arguments": json.dumps({"answer_status":"PARTIAL"})}},
            ]}

    async def read(proposal):
        seen.append(proposal.device)
        return True, None

    def submit(*_):
        pytest.fail("Malformed arguments reached the discovery transaction")

    (result, stop, calls, _), events = await exercise(
        context(), Model(), read, submit=submit,
    )
    assert result is not None and stop == "SUBMITTED" and calls == 2
    results = {data["tool_call_id"]: data for kind, data in events if kind == "scoping_tool_result"}
    assert results["bad"]["code"] == "json_invalid"
    if sibling == "observe":
        assert seen == ["CE"] and results["sibling"]["status"] == "EXECUTED"
    else:
        assert not seen and results["sibling"]["status"] == "REJECTED"


async def test_invalid_result_does_not_start_closing_after_context_expires():
    from anthill.contracts.errors import ContractViolation

    model = ScriptedNativeModel([invoke("report", {"observation_refs": ["obs:fake"]})])
    checks = 0

    def check_context():
        nonlocal checks
        checks += 1
        if checks == 3:
            raise ContractViolation("SCOPING_CONTEXT_EXPIRED")

    (result, stop, calls, _), _ = await exercise(
        context(), model, None, check_retry=check_context,
    )
    assert result is None and stop == "SCOPING_CONTEXT_EXPIRED" and calls == 1


async def test_parallel_tool_calls_execute_and_preserve_complete_history():
    class ParallelModel:
        def __init__(self):
            self.calls = 0

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            assert role == "diagnosis.scoping"
            if self.calls == 1:
                return {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "first", "type": "function", "function": {"name": "observe", "arguments": json.dumps(READ)}},
                    {"id": "second", "type": "function", "function": {"name": "observe", "arguments": json.dumps(READ)}},
                ]}
            assert [row["role"] for row in messages] == ["assistant", "tool", "tool", "user"]
            assert [call["id"] for call in messages[0]["tool_calls"]] == ["first", "second"]
            assert [row["tool_call_id"] for row in messages[1:3]] == ["first", "second"]
            assert all(json.loads(row["content"])["status"] == "executed" for row in messages[1:3])
            assert "admission_feedback" not in json.loads(messages[-1]["content"])
            return {"role": "assistant", "content": None, "tool_calls": [{"id": "final", "type": "function", "function": {"name": "report", "arguments": json.dumps({"answer_status": "PARTIAL", "limitations": ["Peer"]})}}]}

    seen = []
    async def read(proposal):
        seen.append(proposal.device)
        return True, None

    model = ParallelModel()
    (returned, stop, calls, _), events = await exercise(context(), model, read)
    assert seen == ["CE", "CE"]
    assert stop == "SUBMITTED" and calls == 2 and returned.limitations == ("Peer",)
    assert [e[1]["status"] for e in events if e[0] == "scoping_tool_result"] == ["EXECUTED", "EXECUTED"]


async def test_auto_echo_submits_all_candidates_and_confirms_only_after_model_response(monkeypatch):
    class Access:
        relations = path_query = None
        allow_text = True
        def __init__(self):
            self.receipts = []
            self.pending = None
            self.working_set = WorkingSet(None)
        def available(self, _): return 100
        def remaining(self): return {}
        def authorize_wire(self, payload, results):
            # Stand-in for EvidenceAccess in this focused delivery timing test.
            # Accept only the two exact synthetic candidates selected above.
            windows = material_ranges(payload)
            assert {row["ref"] for row in windows} <= {"obs:1", "obs:2"}
            assert all(row["text"] == "x" * 4096 and row["stream"] == "stdout"
                       and (row["start_byte"], row["end_byte"]) == (0, 4096)
                       for row in windows)
            assert all("windows" not in row.get("evidence_access_feedback", {}) for row in results)
        def take_feedback(self): return None
        def cursor_refs(self): return frozenset()
        def spans(self, **_): return ()
        def confirm_topology_versions(self, view):
            assert not view.get("edges") and not view.get("nodes")
        def delivered(self, *_): pass
        def archived_stdout_hint(self, oid, **_):
            return {"observation_ids": [oid], "stream": "stdout", "captured_bytes": 6000}
        def execute(self, action, **_):
            row = action.root
            assert row.byte_range is None and row.line is None
            self.pending = {"status": "OK", "windows": [{
                "text": "x" * 4096, "observation_id": row.observation_ids[0],
                "stream": "stdout", "start_byte": 0, "end_byte": 4096,
            }]}
        def detach_feedback(self): return self.pending, {}, None
        def raw_turn_capacity(self): return 8192
        def dispatch_working_set(self, *_args, **_kwargs): pass
        def revalidate_detached(self, state, _invocation, *, current_only=False):
            return state
        def confirm_working_set(self, _, windows):
            self.receipts.extend(windows)
            return ()

    from anthill.workbench import working_set

    def select_working_set(self, feedbacks, **_):
        if not feedbacks:
            return []
        assert len(feedbacks) == 3
        first, second, omitted = [feedback.pop("windows") for feedback in feedbacks]
        assert all(len(batch[0]["text"]) == 4096 for batch in (first, second, omitted))
        feedbacks[2].update(code="WORKING_SET_CAPACITY", undelivered_ranges=[[0, 4096]])
        return first + second

    monkeypatch.setattr(working_set, "select_working_set", select_working_set)
    access = Access()
    class Model:
        def __init__(self): self.calls = 0
        def project_payload(self, payload):
            if isinstance(payload, dict) and "evidence_access_feedback" in payload:
                payload = {**payload, "projection_count": payload.get("projection_count", 0) + 1}
            return payload
        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return {"role": "assistant", "tool_calls": [
                    {"id": str(i), "type": "function", "function": {
                        "name": "observe", "arguments": json.dumps(READ)}} for i in range(3)]}
            assert [json.loads(m["content"])["projection_count"] for m in messages[1:4]] == [1, 1, 1]
            assert not access.receipts
            results = [json.loads(m["content"])["evidence_access_feedback"] for m in messages[1:4]]
            windows = material_ranges(json.loads(messages[-1]["content"]))
            assert [len(row["text"]) for row in windows] == [4096, 4096]
            assert all("windows" not in row for row in results[:2])
            assert results[2]["code"] == "WORKING_SET_CAPACITY"
            assert results[2]["undelivered_ranges"] == [[0, 4096]]
            return {"role": "assistant", "tool_calls": [{"id": "done", "type": "function",
                "function": {"name": "report", "arguments": json.dumps({"answer_status": "PARTIAL", "limitations": ["Peer"]})}}]}
    request = ScopingRequestPayload(question="Which peer?", purpose="Identify the local peer.")
    read_count = 0

    async def read(proposal, allow_new):
        nonlocal read_count
        read_count += 1
        return True, None, f"obs:{read_count}"
    result = await investigate_structure(
        role_session=RoleSession(), delivered_evidence=set(), skills=SkillSessionState(SkillRegistry({})),
        validate_handoff=lambda *_: None,
        agent=ModelScopingAgent(Model(), roles=AgentRoleRegistry.from_package()),
        delegation_id="scope:test",
        goal=None, directed_payload=request, pack=context, read=read, load_skill=lambda _: None, access=access,
        available=lambda r: 4 if r is BudgetResource.LLM_CALL else 8 if r is BudgetResource.NETWORK_READ else access.available(r), seconds=lambda: 30, audit=lambda *_: None,
        project=scoping_model_input)
    assert result[1] == "SUBMITTED"
    assert len(access.receipts) == 2


async def test_batch_revalidates_calls_and_read_budget():
    ledger = BudgetLedger({BudgetResource.NETWORK_READ: 1})
    seen = []

    class BatchModel:
        def __init__(self):
            self.calls = 0

        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            if self.calls == 1:
                def call(id, args):
                    return {"id": id, "type": "function", "function": {
                        "name": "observe", "arguments": json.dumps(args)}}
                return {"role": "assistant", "tool_calls": [
                    call("unauthorized", {**READ, "device": "ISP"}),
                    call("first", READ), call("second", READ),
                ]}
            responses = messages[-4:-1]
            assert [row["tool_call_id"] for row in responses] == ["unauthorized", "first", "second"]
            assert json.loads(responses[0]["content"])["code"] == "DISCOVER_DEVICE_NOT_AUTHORIZED"
            assert json.loads(responses[1]["content"])["status"] == "executed"
            assert json.loads(responses[2]["content"])["feedback"]["code"] == "NO_BUDGET"
            return {"role": "assistant", "tool_calls": [{"id": "done", "type": "function",
                "function": {"name": "report", "arguments": json.dumps({"answer_status": "PARTIAL", "limitations": ["Peer"]})}}]}

    async def read(proposal, allow_new):
        seen.append(allow_new)
        if not allow_new:
            return False, {"code": "NO_BUDGET"}
        ledger.reserve("read", {BudgetResource.NETWORK_READ: 1})
        ledger.commit("read", {BudgetResource.NETWORK_READ: 1})
        return True, None

    (returned, stop, calls, _), _ = await exercise(context(), BatchModel(), read,
        read_with_budget=True, ledger=ledger)
    assert seen == [True, False]
    assert ledger.used[BudgetResource.NETWORK_READ] == 1
    assert stop == "SUBMITTED" and calls == 2 and returned.limitations == ("Peer",)


async def test_terminal_action_rejects_reads_individually():
    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            def call(call_id, name, args):
                return {"id": call_id, "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}}
            report = call("done", "report", {"answer_status": "PARTIAL", "limitations": ["Peer"]})
            results = [row for row in messages if row["role"] == "tool"]
            if results:
                assert [row["tool_call_id"] for row in results] == ["first", "done", "after"]
                assert all(json.loads(row["content"])["code"] == "SCOPING_BATCH_CONFLICT" for row in results)
                return {"role": "assistant", "tool_calls": [report]}
            return {"role": "assistant", "tool_calls": [
                call("first", "observe", READ), report, call("after", "observe", READ),
            ]}

    seen = []
    async def read(proposal):
        seen.append(proposal.device)
        return False, {"code": "READ_FAILED"}

    (returned, stop, calls, _), events = await exercise(context(), Model(), read)
    assert not seen and stop == "SUBMITTED" and calls == 1
    assert returned.limitations == ("Peer",)
    assert [event[1]["status"] for event in events if event[0] == "scoping_tool_result"] == [
        "REJECTED", "REJECTED",
    ]


async def test_repeated_actions_remain_available_until_budget_limit():
    class Model:
        def __init__(self):
            self.calls = 0
        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            return {"role": "assistant", "tool_calls": [
                {"id": f"{self.calls}-{i}", "type": "function", "function": {
                    "name": "observe", "arguments": json.dumps(READ)}} for i in range(2)]}
    model = Model()
    seen = []
    async def read(proposal):
        seen.append(proposal.device)
        return True, None
    (_, stop, calls, _), _ = await exercise(context(), model, read, max_turns=6)
    assert stop == "SCOPING_MODEL_BUDGET" and calls == model.calls == 6
    assert len(seen) == 10


async def test_zero_read_budget_still_returns_existing_evidence():
    def finish(messages, tools):
        payload = json.loads(messages[-1]["content"])
        assert payload["remaining_resources"]["NETWORK_READ"] == 0
        assert payload["context_pack"]["evidence_summary"][0]["evidence_id"] == "ev:existing"
        return "report", {"answer_status": "PARTIAL"}

    model = ScriptedNativeModel([finish])
    (returned, stop, calls, _), _ = await exercise(context(evidence=True), model, no_read, read_budget=0)
    assert stop == "SUBMITTED" and calls == 1 and returned.answer_status


async def test_zero_read_budget_preserves_cache_lookup_and_finish():
    def finish(messages, tools):
        assert json.loads(messages[-1]["content"])["remaining_resources"]["NETWORK_READ"] == 0
        assert "observe" in tool_names(tools)
        return "report", {"answer_status": "PARTIAL", "limitations": ["Peer state"]}

    (returned, stop, calls, _), _ = await exercise(
        context(evidence=True), ScriptedNativeModel([finish]), no_read, read_budget=0,
    )
    assert stop == "SUBMITTED" and calls == 1
    assert returned.limitations == ("Peer state",)


async def no_read(_):
    pytest.fail("network read must not be dispatched")


async def test_native_messages_keep_one_projected_snapshot():
    from time import monotonic

    from anthill.host.structured import MeteredStructuredModel

    pack = context(evidence=True)
    pack = pack.model_copy(update={"target_epochs": ContextEpochs(
        config_epoch="clab:secret:config", state_epoch="clab:secret:state"),
        "evidence_summary": (pack.evidence_summary[0].model_copy(update={"fact": {"large": "x" * 60000}}),)})
    def step(messages, tools):
        previous = len(scripted.rounds) - 1
        assert [message["role"] for message in messages] == ["assistant", "tool"] * previous + ["user"]
        assert [message["tool_call_id"] for message in messages[1:-1:2]] == [
            f"call-{number}" for number in range(1, previous + 1)
        ]
        assert all(
            json.loads(message["content"])["delivery_context"] == "HISTORICAL_REQUEST"
            for message in messages[1:-3:2]
        )
        assert sum(message["role"] == "user" for message in messages) == 1
        assert "clab:secret" not in json.dumps(messages)
        assert len(json.dumps(messages).encode()) < 100_000
        return "learn", {"query": "bgp"}
    def finish(messages, tools):
        step(messages, tools)
        return "report", {"answer_status": "PARTIAL", "limitations": ["Peer"]}
    turns = 6
    scripted = ScriptedNativeModel([step] * (turns - 1) + [finish])
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 8, BudgetResource.LLM_CALL: 10})
    model = MeteredStructuredModel(scripted, budget, monotonic() + 60, "secret")
    request = ScopingRequestPayload(question="Which peer?", purpose="Identify the local peer.")
    returned, stop, calls, trigger = await investigate_structure(
        role_session=RoleSession(), delivered_evidence=set(), skills=SkillSessionState(SkillRegistry({})),
        validate_handoff=lambda *_: None,
        agent=ModelScopingAgent(model, roles=AgentRoleRegistry.from_package()),
        delegation_id="scope:test", goal=None, directed_payload=request, pack=lambda: pack,
        read=lambda *_: None, load_skill=lambda _: None, access=None,
        available=lambda r: max(0, turns - budget.used.get(r, 0)) if r is BudgetResource.LLM_CALL else budget.available(r), seconds=lambda: 30,
        audit=lambda *_: None, project=scoping_model_input,
    )
    assert trigger == "MODEL_BUDGET"
    assert stop == "SUBMITTED_AT_LIMIT" and calls == turns and returned.limitations == ("Peer",)


async def test_long_summary_does_not_bypass_other_field_validation():
    model = ScriptedNativeModel([
        invoke("report", {"summary": "证" * 2001, "answer_status": "PARTIAL", "limitations": ["Peer"], "unexpected": True}),
        invoke("report", {"answer_status": "PARTIAL", "limitations": ["Peer"]}),
    ])
    (returned, stop, calls, _), events = await exercise(context(), model, no_read)
    assert stop == "SUBMITTED" and calls == 2 and returned.answer_status == "PARTIAL"
    assert any(event[1].get("status") == "REJECTED" for event in events)


async def test_existing_evidence_is_cited_without_new_reads():
    def finish(messages, tools):
        payload = json.loads(messages[-1]["content"])
        [row] = payload["context_pack"]["evidence_summary"]
        assert row["evidence_id"] == "ev:existing" and row["fact"]["peers"][0]["state"] == "Established"
        return "report", {"answer_status": "PARTIAL"}
    model = ScriptedNativeModel([finish])
    (returned, stop, calls, _), events = await exercise(context(evidence=True), model, no_read)
    assert stop == "SUBMITTED" and calls == 1 and returned.answer_status


async def test_failed_read_feedback_is_returned_to_native_model():
    observed = []
    async def read(proposal):
        observed.append(proposal)
        return False, {"code": "READ_FAILED", "reason": "controlled read failure"}
    def finish(messages, tools):
        reply = json.loads(messages[-2]["content"])
        assert messages[-2]["tool_call_id"] == "call-1"
        assert reply["status"] == "rejected" and reply["feedback"]["code"] == "READ_FAILED"
        return "report", {"answer_status": "PARTIAL", "limitations": ["READ_FAILED"]}
    model = ScriptedNativeModel([invoke("observe", READ), finish])
    (returned, stop, calls, _), _ = await exercise(context(), model, read)
    assert len(observed) == 1 and stop == "SUBMITTED" and calls == 2
    assert returned.limitations == ("READ_FAILED",)


async def test_unavailable_view_is_not_exposed_or_dispatched():
    def attempt(messages, tools):
        assert "observe" not in tool_names(tools)
        return "observe", READ
    def finish(messages, tools):
        assert json.loads(messages[-2]["content"])["code"] == "TOOL_NOT_EXPOSED"
        return "report", {"answer_status": "PARTIAL", "limitations": ["View unavailable"]}
    model = ScriptedNativeModel([attempt, finish])
    (returned, stop, calls, _), events = await exercise(context(operations={}), model, no_read)
    assert stop == "SUBMITTED" and calls == 2 and returned.limitations == ("View unavailable",)
    assert events[1][1]["reason"]["code"] == "TOOL_NOT_EXPOSED"


async def test_unauthorized_device_is_rejected_even_if_model_calls_it():
    def attempt(messages, tools):
        schema = next(t for t in tools if t["function"]["name"] == "observe")["function"]["parameters"]
        assert schema["properties"]["device"]["enum"] == ["CE"]
        return "observe", {**READ, "device": "ISP"}
    def finish(messages, tools):
        assert json.loads(messages[-2]["content"])["code"] == "DISCOVER_DEVICE_NOT_AUTHORIZED"
        return "report", {"answer_status": "PARTIAL", "limitations": ["ISP access denied"]}
    model = ScriptedNativeModel([attempt, finish])
    (returned, stop, calls, _), _ = await exercise(context(), model, no_read)
    assert stop == "SUBMITTED" and calls == 2 and returned.limitations == ("ISP access denied",)


@pytest.mark.parametrize("failure_kind,expected_reads", [("assistant_received", 0), ("tool_outcome", 1)])
async def test_delegated_archive_failure_stops_without_repeating_a_real_read(
    tmp_path, monkeypatch, failure_kind, expected_reads,
):
    from anthill.infrastructure.agent_backends.model_debug import LocalGroupedInteractionArchive

    delegation = "scoping:case:controlled:3:accepted-parent-action"
    actor = f"diagnosis.scoping:{delegation}"
    archive = LocalGroupedInteractionArchive(
        tmp_path / "private", "case:controlled", actor, None, role="diagnosis.scoping",
    )
    append = archive.append
    model = ScriptedNativeModel([invoke("observe", READ)])
    reads = []
    trace = []

    def save(kind, binding, payload):
        if kind == failure_kind:
            return {"status": "UNAVAILABLE"}
        return append(kind, binding, payload)

    async def observe(proposal, allow_new):
        assert allow_new
        reads.append(proposal.device)
        return True, None, "obs:committed-before-record-failure"

    monkeypatch.setattr(archive, "append", save)
    request = ScopingRequestPayload(question="Which peer?", purpose="Identify the local peer.")
    result = await investigate_structure(
        role_session=RoleSession(), delivered_evidence=set(), skills=SkillSessionState(SkillRegistry({})),
        validate_handoff=lambda *_: None,
        agent=ModelScopingAgent(model, roles=AgentRoleRegistry.from_package()),
        goal=None, directed_payload=request, delegation_id=delegation,
        pack=context, project=scoping_model_input, read=observe,
        load_skill=lambda _: None, access=None,
        available=lambda _: 4, seconds=lambda: 30,
        audit=lambda kind, data: trace.append((kind, data)), delegated_archive=archive,
    )

    assert result[:3] == (None, "SCOPING_INTERACTION_RECORD_FAILED", 1)
    assert reads == ["CE"] * expected_reads
    assert len(model.rounds) == 1
    [failure] = [data for kind, data in trace if kind == f"scoping_interaction_{failure_kind}"]
    assert failure["actor"] == actor and failure["record"] == {"status": "UNAVAILABLE"}
    assert READ["purpose"] not in json.dumps(trace)
    frames = [json.loads(path.read_text()) for path in (tmp_path / "private").glob("*/*/*.jsonl")]
    assert len(frames) == expected_reads
    if expected_reads:
        assistant = frames[0]["payload"]
        assert assistant["tool_calls"][0]["function"]["arguments"] == json.dumps(READ)
