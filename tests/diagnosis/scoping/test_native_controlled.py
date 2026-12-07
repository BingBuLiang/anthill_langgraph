"""Controlled native Scoping orchestration without GDA/HVA or live network."""
import json
from datetime import UTC, datetime

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.dynamic_scoping import (
    investigate_structure,
)
from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    EvidenceSummary,
    PackContextNeeds,
    PackTopology,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
)
from anthill.contracts.evidence import Coverage, VersionAnchor
from anthill.contracts.scopes import ScopeReadiness
from anthill.contracts.scoping import ScopingGoal
from anthill.diagnosis.scoping.agent import ModelScopingAgent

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
            frontier_targets=(), protocol_domains=(), candidate_domains=()),
        target_epochs=ContextEpochs(config_epoch="config:1", state_epoch="state:1"),
        topology=PackTopology(),
        context_needs=PackContextNeeds(revision=0), evidence_summary=summary,
        available_capabilities=(), budget_stage="VERIFICATION", remaining_budget={},
        authorized_investigation={"network_read_operations_by_device": operations if operations is not None else {"CE": [OP]}},
    )


def test_scoping_view_retains_evidence_and_authorization_without_mutating_host_context():
    pack = context(evidence=True)
    original = pack.model_dump(mode="json", exclude_defaults=True)
    view = DiagnosisContextProjector.scoping_model_input(pack)
    assert view["diagnosis_goal"] == original["diagnosis_goal"]
    assert view["task_constraints"] == {
        key: value for key, value in original["task_constraints"].items()
        if key not in {"revision", "readable_devices", "allowed_operations"}
    }
    assert view["authorized_investigation"] == original["authorized_investigation"]
    assert view["evidence_summary"] == [
        {key: value for key, value in row.items() if key != "version"}
        for row in original["evidence_summary"]
    ]
    assert "budget_stage" not in view
    assert pack.model_dump(mode="json", exclude_defaults=True) == original


def test_scoping_view_keeps_one_edge_with_multiple_sources():
    from anthill.contracts.claims import ObjectRef
    from anthill.contracts.scoping import TopologyEdgeDetail, TopologySupport

    left, right = (ObjectRef(object_type="INTERFACE", identity={"device": dev, "name": "eth0"})
                   for dev in ("CE", "ISP"))
    edge = TopologyEdgeDetail(
        id="topology:edge:fixture", relation_type="PHYSICAL_LINK",
        source_object=left, target_object=right,
        sources=tuple(TopologySupport(
            edge_ref="topology:edge:fixture", origin=origin, applicability="CURRENT",
            material_refs=(ref,),
        ) for origin, ref in (("AGENT_PROPOSED", "receipt:a"), ("OBSERVATION_DERIVED", "ev:b"))),
    )
    pack = context().model_copy(update={"topology": PackTopology(edges=(edge,))})
    [visible] = DiagnosisContextProjector.scoping_model_input(pack)["topology"]["edges"]
    assert visible == edge.model_dump(mode="json", exclude_defaults=True)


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


async def exercise(pack, model, read, *, max_no_progress=3, read_budget=8,
                   read_with_budget=False, ledger=None, max_turns=4, submit=None,
                   check_retry=lambda: None):
    events = []
    goal = ScopingGoal(objective="Identify CE peer", known_objects=(ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"}),),
        structural_unknowns=("Which peer?",), expected_result="Peer evidence", boundary_devices=("CE",))
    async def dispatch(proposal, allow_new):
        if read_with_budget:
            return await read(proposal, allow_new)
        return await read(proposal)

    result = await investigate_structure(
        agent=ModelScopingAgent(model), delegation_id="scope:test", goal=goal, pack=lambda: pack,
        read=dispatch, load_skill=lambda _: (False, "UNAVAILABLE"), access=None,
        available=lambda r: (
            max_turns - model.calls if r is BudgetResource.LLM_CALL and isinstance(getattr(model, "calls", None), int)
            else max_turns if r is BudgetResource.LLM_CALL
            else ledger.available(r) if ledger is not None
            else read_budget if r is BudgetResource.NETWORK_READ else 0
        ), seconds=lambda: 30,
        submit=submit, check_retry=check_retry, project=DiagnosisContextProjector.scoping_model_input,
        audit=lambda name, data: events.append((name, data)),
    )
    return result, events


@pytest.mark.parametrize("sibling", ["read_network", "return_result"])
async def test_malformed_update_isolates_reads_and_blocks_dependent_end(sibling):
    seen = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            if len(messages) == 1:
                arguments = json.dumps(READ) if sibling == "read_network" else "{}"
                return {"role": "assistant", "tool_calls": [
                    {"type": "function", "id": "bad", "function": {
                        "name": "submit_topology_update", "arguments": '{"objects": [],}'}},
                    {"type": "function", "id": "sibling", "function": {
                        "name": sibling, "arguments": arguments}},
                ]}
            payload = json.loads(messages[-1]["content"])
            assert "admission_feedback" not in payload
            bad = next(row for row in messages if row.get("tool_call_id") == "bad")
            assert json.loads(bad["content"])["code"] == "json_invalid"
            return {"role": "assistant", "tool_calls": [
                {"type": "function", "id": "done", "function": {
                    "name": "return_result", "arguments": "{}"}},
            ]}

    async def read(proposal):
        seen.append(proposal.device)
        return True, None

    def submit(*_):
        pytest.fail("Malformed arguments reached the discovery transaction")

    (result, stop, calls), events = await exercise(
        context(), Model(), read, max_no_progress=1, submit=submit,
    )
    assert result is not None and stop == "RETURN_RESULT" and calls == 2
    results = {data["tool_call_id"]: data for kind, data in events if kind == "scoping_tool_result"}
    assert results["bad"]["code"] == "json_invalid"
    if sibling == "read_network":
        assert seen == ["CE"] and results["sibling"]["status"] == "EXECUTED"
    else:
        assert not seen and results["sibling"]["code"] == "TOPOLOGY_CORRECTION_REQUIRED"


async def test_invalid_result_does_not_start_closing_after_context_expires():
    from anthill.contracts.errors import ContractViolation

    model = ScriptedNativeModel([invoke("return_result", {"observation_refs": ["obs:fake"]})])
    checks = 0

    def check_context():
        nonlocal checks
        checks += 1
        if checks == 3:
            raise ContractViolation("SCOPING_CONTEXT_EXPIRED")

    (result, stop, calls), _ = await exercise(
        context(), model, None, max_no_progress=1, check_retry=check_context,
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
                    {"id": "first", "type": "function", "function": {"name": "read_network", "arguments": json.dumps(READ)}},
                    {"id": "second", "type": "function", "function": {"name": "read_network", "arguments": json.dumps(READ)}},
                ]}
            assert [row["role"] for row in messages] == ["assistant", "tool", "tool", "user"]
            assert [call["id"] for call in messages[0]["tool_calls"]] == ["first", "second"]
            assert [row["tool_call_id"] for row in messages[1:3]] == ["first", "second"]
            assert all(json.loads(row["content"])["status"] == "executed" for row in messages[1:3])
            assert "admission_feedback" not in json.loads(messages[-1]["content"])
            return {"role": "assistant", "content": None, "tool_calls": [{"id": "final", "type": "function", "function": {"name": "return_result", "arguments": json.dumps({"unresolved": ["Peer"]})}}]}

    seen = []
    async def read(proposal):
        seen.append(proposal.device)
        return True, None

    model = ParallelModel()
    (returned, stop, calls), events = await exercise(context(), model, read)
    assert seen == ["CE", "CE"]
    assert stop == "RETURN_RESULT" and calls == 2 and returned.unresolved == ("Peer",)
    assert [e[1]["status"] for e in events if e[0] == "scoping_tool_result"] == ["EXECUTED", "EXECUTED", "ACCEPTED"]


async def test_auto_echo_submits_all_candidates_and_confirms_only_after_model_response():
    class Access:
        relations = path_query = None
        allow_text = True
        def __init__(self):
            self.receipts = []
            self.pending = None
        def available(self, _): return 100
        def remaining(self): return {}
        def select_working_set(self, feedbacks, **_):
            if not feedbacks:
                return []
            assert len(feedbacks) == 3
            first, second, omitted = [feedback.pop("windows") for feedback in feedbacks]
            assert all(len(batch[0]["text"]) == 4096 for batch in (first, second, omitted))
            feedbacks[2].update(code="WORKING_SET_CAPACITY", undelivered_ranges=[[0, 4096]])
            return first + second
        def take_feedback(self): return None
        def cursor_refs(self): return frozenset()
        def spans(self, **_): return ()
        def delivered(self, *_): pass
        def archived_stdout_hint(self, oid, **_):
            return {"observation_ids": [oid], "stream": "stdout", "captured_bytes": 6000}
        def execute(self, action, **_):
            row = action.root
            self.pending = {"status": "OK", "windows": [{
                "text": "x" * row.byte_range[1], "observation_id": row.observation_ids[0],
                "stream": "stdout", "start_byte": 0, "end_byte": row.byte_range[1],
            }]}
        def detach_feedback(self): return self.pending, {}, None
        def raw_turn_capacity(self): return 8192
        def dispatch_working_set(self, *_args, **_kwargs): pass
        def revalidate_detached(self, state, _invocation): return state
        def confirm_working_set(self, _, windows, *, fold_idle):
            self.receipts.extend(windows)
            return ()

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
                        "name": "read_network", "arguments": json.dumps(READ)}} for i in range(3)]}
            assert [json.loads(m["content"])["projection_count"] for m in messages[1:4]] == [1, 1, 1]
            assert not access.receipts
            results = [json.loads(m["content"])["evidence_access_feedback"] for m in messages[1:4]]
            windows = json.loads(messages[-1]["content"])["evidence_working_set"]
            assert [len(row["text"]) for row in windows] == [4096, 4096]
            assert all("windows" not in row for row in results[:2])
            assert results[2]["code"] == "WORKING_SET_CAPACITY"
            assert results[2]["undelivered_ranges"] == [[0, 4096]]
            return {"role": "assistant", "tool_calls": [{"id": "done", "type": "function",
                "function": {"name": "return_result", "arguments": json.dumps({"unresolved": ["Peer"]})}}]}
    goal = ScopingGoal(objective="Identify CE peer", known_objects=(ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"}),), structural_unknowns=("Which peer?",),
        expected_result="Peer evidence", boundary_devices=("CE",))
    read_count = 0

    async def read(proposal, allow_new):
        nonlocal read_count
        read_count += 1
        return True, None, f"obs:{read_count}"
    result = await investigate_structure(agent=ModelScopingAgent(Model()), delegation_id="scope:test",
        goal=goal, pack=context, read=read, load_skill=lambda _: (False, None), access=access,
        available=lambda r: 4 if r is BudgetResource.LLM_CALL else 8 if r is BudgetResource.NETWORK_READ else access.available(r), seconds=lambda: 30, audit=lambda *_: None,
        project=DiagnosisContextProjector.scoping_model_input)
    assert result[1] == "RETURN_RESULT"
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
                        "name": "read_network", "arguments": json.dumps(args)}}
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
                "function": {"name": "return_result", "arguments": json.dumps({"unresolved": ["Peer"]})}}]}

    async def read(proposal, allow_new):
        seen.append(allow_new)
        if not allow_new:
            return False, {"code": "NO_BUDGET"}
        ledger.reserve("read", {BudgetResource.NETWORK_READ: 1})
        ledger.commit("read", {BudgetResource.NETWORK_READ: 1})
        return True, None

    (returned, stop, calls), _ = await exercise(context(), BatchModel(), read,
        read_with_budget=True, ledger=ledger)
    assert seen == [True, False]
    assert ledger.used[BudgetResource.NETWORK_READ] == 1
    assert stop == "RETURN_RESULT" and calls == 2 and returned.unresolved == ("Peer",)


async def test_terminal_action_rejects_reads_individually():
    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            def call(call_id, name, args):
                return {"id": call_id, "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}}
            report = call("done", "return_result", {"unresolved": ["Peer"]})
            results = [row for row in messages if row["role"] == "tool"]
            if results:
                assert [row["tool_call_id"] for row in results] == ["first", "done", "after"]
                assert all(json.loads(row["content"])["code"] == "SCOPING_BATCH_CONFLICT" for row in results)
                return {"role": "assistant", "tool_calls": [report]}
            return {"role": "assistant", "tool_calls": [
                call("first", "read_network", READ), report, call("after", "read_network", READ),
            ]}

    seen = []
    async def read(proposal):
        seen.append(proposal.device)
        return False, {"code": "READ_FAILED"}

    (returned, stop, calls), events = await exercise(context(), Model(), read)
    assert not seen and stop == "RETURN_RESULT" and calls == 1
    assert returned.unresolved == ("Peer",)
    assert [event[1]["status"] for event in events if event[0] == "scoping_tool_result"] == [
        "REJECTED", "REJECTED", "ACCEPTED",
    ]


async def test_batch_actions_without_new_material_do_not_avoid_stall():
    class Model:
        def __init__(self):
            self.calls = 0
        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            return {"role": "assistant", "tool_calls": [
                {"id": f"{self.calls}-{i}", "type": "function", "function": {
                    "name": "read_network", "arguments": json.dumps(READ)}} for i in range(2)]}
    model = Model()
    seen = []
    async def read(proposal):
        seen.append(proposal.device)
        return True, None
    (_, stop, calls), _ = await exercise(context(), model, read, max_turns=6)
    assert stop == "SCOPING_NO_PROGRESS" and calls == model.calls == 2
    assert len(seen) == 4


async def test_evidence_batch_delivers_every_result():
    current = [context()]
    fresh = context(evidence=True).evidence_summary[0].model_copy(update={"evidence_id": "ev:new"})
    ledger = BudgetLedger({BudgetResource.NETWORK_READ: 8, BudgetResource.EVIDENCE_ACCESS: 2})

    class Access:
        allow_text = False

        def __init__(self):
            self.staged = None
            self.deliveries = []
            self.rejection_code = None
        def remaining(self): return {}
        def select_working_set(self, feedbacks, **_):
            return [row for feedback in feedbacks for row in feedback.pop("windows", [])]
        def take_feedback(self):
            return None
        def cursor_refs(self):
            return frozenset()
        def available(self, resource):
            return ledger.available(resource)
        def spans(self, **kwargs):
            return ()
        def delivered_span(self, *args, **kwargs):
            return False
        def delivered(self, feedback, _):
            if feedback and "normalized_evidence" in feedback:
                self.deliveries.append(feedback["normalized_evidence"]["evidence_id"])
        def execute(self, request, **_):
            number = len(ledger.completed) + 1
            ledger.reserve(str(number), {BudgetResource.EVIDENCE_ACCESS: 1})
            ledger.commit(str(number), {BudgetResource.EVIDENCE_ACCESS: 1})
            self.staged = ({"status": "OK", "normalized_evidence": {"evidence_id": f"ev:{number}", "fact": {"name": "peer"}},
                            "active": True, "epoch_match": "MATCH"}, {}, None)
            current[0] = current[0].model_copy(update={"evidence_summary": (fresh,)})
            return True
        def detach_feedback(self):
            result, self.staged = self.staged, None
            return result
        def raw_turn_capacity(self):
            return 8192
        def dispatch_working_set(self, *_args, **_kwargs):
            pass
        def revalidate_detached(self, state, _invocation):
            return state
        def confirm_working_set(self, *_, fold_idle):
            return ()

    access = Access()
    def call(id, name, args):
        return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    class Model:
        def __init__(self):
            self.calls = 0
        async def propose_tools(self, role, instructions, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return {"role": "assistant", "tool_calls": [
                    call("one", "inspect_evidence", {"request": {"operation": "inspect", "ref": "ev:1"}}),
                    call("two", "inspect_evidence", {"request": {"operation": "inspect", "ref": "ev:2"}}),
                ]}
            assert access.deliveries == []
            assert [json.loads(row["content"])["evidence_access_feedback"]["normalized_evidence"]["evidence_id"]
                    for row in messages[1:3]] == ["ev:1", "ev:2"]
            return {"role": "assistant", "tool_calls": [call("done", "return_result", {"sufficiency": "PARTIAL"})]}

    goal = ScopingGoal(objective="Peer", known_objects=(ObjectRef(object_type=ObjectType.DEVICE,
        identity={"device": "CE"}),), structural_unknowns=("Peer?",), expected_result="Peer", boundary_devices=("CE",))
    returned, stop, calls = await investigate_structure(
        agent=ModelScopingAgent(Model()), delegation_id="scope:test", goal=goal, pack=lambda: current[0],
        read=lambda *_: None, load_skill=lambda _: (False, None), access=access,
        available=lambda r: 4 if r is BudgetResource.LLM_CALL else ledger.available(r), seconds=lambda: 30, audit=lambda *_: None,
        project=DiagnosisContextProjector.scoping_model_input,
    )
    assert stop == "RETURN_RESULT" and calls == 2 and returned.sufficiency == "PARTIAL"
    assert access.deliveries == ["ev:1", "ev:2"]
    assert ledger.used[BudgetResource.EVIDENCE_ACCESS] == 2


async def test_zero_read_budget_still_returns_existing_evidence():
    def finish(messages, tools):
        payload = json.loads(messages[-1]["content"])
        assert payload["remaining_resources"]["NETWORK_READ"] == 0
        assert payload["context_pack"]["evidence_summary"][0]["evidence_id"] == "ev:existing"
        return "return_result", {"summary": "Peer state was present in the context."}

    model = ScriptedNativeModel([finish])
    (returned, stop, calls), _ = await exercise(context(evidence=True), model, no_read, read_budget=0)
    assert stop == "RETURN_RESULT" and calls == 1 and returned.summary


async def test_zero_read_budget_preserves_cache_lookup_and_finish():
    def finish(messages, tools):
        assert json.loads(messages[-1]["content"])["remaining_resources"]["NETWORK_READ"] == 0
        assert "read_network" in tool_names(tools)
        return "return_result", {"unresolved": ["Peer state"]}

    (returned, stop, calls), _ = await exercise(
        context(evidence=True), ScriptedNativeModel([finish]), no_read, read_budget=0,
    )
    assert stop == "RETURN_RESULT" and calls == 1
    assert returned.unresolved == ("Peer state",)


async def no_read(_):
    pytest.fail("network read must not be dispatched")


async def test_native_messages_keep_one_projected_snapshot():
    from time import monotonic

    from anthill.diagnosis.agents.structured import MeteredStructuredModel

    pack = context(evidence=True)
    pack = pack.model_copy(update={"target_epochs": ContextEpochs(
        config_epoch="clab:secret:config", state_epoch="clab:secret:state"),
        "evidence_summary": (pack.evidence_summary[0].model_copy(update={"fact": {"large": "x" * 60000}}),)})
    def step(messages, tools):
        assert len(messages) <= 3
        assert sum(message["role"] == "user" for message in messages) == 1
        assert "clab:secret" not in json.dumps(messages)
        assert len(json.dumps(messages).encode()) < 100_000
        return "load_skill", {"query": "bgp"}
    def finish(messages, tools):
        step(messages, tools)
        return "return_result", {"unresolved": ["Peer"]}
    scripted = ScriptedNativeModel([step, step, step, finish])
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 8, BudgetResource.LLM_CALL: 10})
    model = MeteredStructuredModel(scripted, budget, monotonic() + 60, "secret")
    goal = ScopingGoal(objective="Peer", known_objects=(ObjectRef(object_type=ObjectType.DEVICE,
        identity={"device": "CE"}),), structural_unknowns=("Peer?",), expected_result="Peer",
        boundary_devices=("CE",))
    returned, stop, calls = await investigate_structure(
        agent=ModelScopingAgent(model), delegation_id="scope:test", goal=goal, pack=lambda: pack,
        read=lambda *_: None, load_skill=lambda _: (True, None), access=None,
        available=lambda r: max(0, 4 - budget.used.get(r, 0)) if r is BudgetResource.LLM_CALL else budget.available(r), seconds=lambda: 30,
        audit=lambda *_: None, project=DiagnosisContextProjector.scoping_model_input,
    )
    assert stop == "RETURN_RESULT_ASSISTED" and calls == 4 and returned.unresolved == ("Peer",)


async def test_long_summary_is_preserved():
    model = ScriptedNativeModel([invoke("return_result", {"summary": "证" * 2001, "unresolved": ["Peer"]})])
    (returned, stop, _), events = await exercise(context(), model, no_read)
    assert stop == "RETURN_RESULT" and returned.summary == "证" * 2001
    assert events[-1][1]["status"] == "ACCEPTED"
    schema = model.rounds[0][1]
    result_tool = next(tool for tool in schema if tool["function"]["name"] == "return_result")
    summary_schema = result_tool["function"]["parameters"]["properties"]["summary"]
    assert all("maxLength" not in branch for branch in summary_schema["anyOf"])


async def test_long_summary_does_not_bypass_other_field_validation():
    model = ScriptedNativeModel([
        invoke("return_result", {"summary": "证" * 2001, "unresolved": ["Peer"], "unexpected": True}),
        invoke("return_result", {"unresolved": ["Peer"]}),
    ])
    (returned, stop, calls), events = await exercise(context(), model, no_read)
    assert stop == "RETURN_RESULT" and calls == 2 and returned.summary is None
    assert any(event[1].get("status") == "REJECTED" for event in events)


async def test_existing_evidence_is_cited_without_new_reads():
    def finish(messages, tools):
        payload = json.loads(messages[-1]["content"])
        [row] = payload["context_pack"]["evidence_summary"]
        assert row["evidence_id"] == "ev:existing" and row["fact"]["peers"][0]["state"] == "Established"
        return "return_result", {"summary": "CE reports an established peer."}
    model = ScriptedNativeModel([finish])
    (returned, stop, calls), events = await exercise(context(evidence=True), model, no_read)
    assert stop == "RETURN_RESULT" and calls == 1 and returned.summary
    assert events[-1][1]["status"] == "ACCEPTED"


async def test_failed_read_feedback_is_returned_to_native_model():
    observed = []
    async def read(proposal):
        observed.append(proposal)
        return False, {"code": "READ_FAILED", "reason": "controlled read failure"}
    def finish(messages, tools):
        reply = json.loads(messages[-2]["content"])
        assert messages[-2]["tool_call_id"] == "call-1"
        assert reply["status"] == "rejected" and reply["feedback"]["code"] == "READ_FAILED"
        return "return_result", {"unresolved": ["Peer state"], "limitations": ["READ_FAILED"]}
    model = ScriptedNativeModel([invoke("read_network", READ), finish])
    (returned, stop, calls), _ = await exercise(context(), model, read)
    assert len(observed) == 1 and stop == "RETURN_RESULT" and calls == 2
    assert returned.unresolved == ("Peer state",) and returned.limitations == ("READ_FAILED",)


async def test_unavailable_view_is_not_exposed_or_dispatched():
    def attempt(messages, tools):
        assert "read_network" not in tool_names(tools)
        return "read_network", READ
    def finish(messages, tools):
        assert json.loads(messages[-2]["content"])["code"] == "TOOL_NOT_EXPOSED"
        return "return_result", {"unresolved": ["Peer state"], "limitations": ["View unavailable"]}
    model = ScriptedNativeModel([attempt, finish])
    (returned, stop, calls), events = await exercise(context(operations={}), model, no_read)
    assert stop == "RETURN_RESULT" and calls == 2 and returned.limitations == ("View unavailable",)
    assert events[1][1]["reason"]["code"] == "TOOL_NOT_EXPOSED"


async def test_unauthorized_device_is_rejected_even_if_model_calls_it():
    def attempt(messages, tools):
        schema = next(t for t in tools if t["function"]["name"] == "read_network")["function"]["parameters"]
        assert schema["properties"]["device"]["enum"] == ["CE"]
        return "read_network", {**READ, "device": "ISP"}
    def finish(messages, tools):
        assert json.loads(messages[-2]["content"])["code"] == "DISCOVER_DEVICE_NOT_AUTHORIZED"
        return "return_result", {"unresolved": ["ISP peer state"], "limitations": ["ISP access denied"]}
    model = ScriptedNativeModel([attempt, finish])
    (returned, stop, calls), _ = await exercise(context(), model, no_read)
    assert stop == "RETURN_RESULT" and calls == 2 and returned.limitations == ("ISP access denied",)
