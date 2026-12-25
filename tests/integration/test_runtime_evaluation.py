"""Authority checks through the production Case, SDK transport and on-disk journal."""

import json
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from anthill.case.records import CaseStatus
from anthill.entrypoints.application import VerificationCaseApplication
from anthill.entrypoints.input import StartDiagnosisCommand
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.host.history import delivered_messages, formal_reports
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest

CASE = "case:independent"
GDA = "diagnosis.general"
HVA = "diagnosis.verifier"
FACT = "E1"
WAIT = ("wait", {})
RECORD_SAMPLE = ("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})


def stored_pin(store, pin):
    """Resolve a wire version independently against the root task's persisted graph."""
    from anthill.reasoning.graph import load_task_graph

    name, version = pin.split("@")
    with store.transaction(write=False) as tx:
        graph = load_task_graph(tx, CASE, tx.execution(CASE)[0])
        assert graph
        return f"{graph.communication_ids()[name]}@{version}"


class OfflineEnvironment:
    directory = SimpleNamespace(
        lab_name="records",
        devices=frozenset({"EXAMPLE"}),

    )
    inventory_source_ref = "inventory:offline"
    snapshot = SimpleNamespace(config_epoch="cfg", state_epoch="state")

    async def connect(self):
        return self

    def with_raw_outputs(self, outputs):
        return self

    def gateway(self, **kwargs):
        return None  # No executable reads in this communication-only environment.


def append_observation(store, fact=FACT, *, epochs=None, data=b"sample state closed"):
    """Only source data is pre-recorded. No request, judgment, subject or receipt is seeded."""
    now = datetime.now(UTC)
    with store.transaction() as tx:
        operation = "READ_CLI"
        sample = "O" + str(len(tx.observations(CASE)) + 1)
        digest = store.raw_outputs(CASE).put(data)
        request = ReadRequest(
            request_id=f"source:{sample}", case_id=CASE, device="EXAMPLE", command="show version"
        )
        source = ObservationRecord(
            observation_id=sample,
            request_id=request.request_id,
            case_id=CASE,
            device="EXAMPLE",
            operation=operation,
            request=request,
            status="SUCCEEDED",
            collected_at=now,
            payload={"executed_command":request.command, **(epochs or {"config_epoch":"cfg", "state_epoch":"state"})},
            raw_archive_status="AVAILABLE",
            raw_output_refs=(RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data),
                                         capture_complete=True),),
        )
        tx.append_observation(source)


def proposal(target, refs, *, second=None):
    location = {
        "device": "EXAMPLE",
        "object": "closed state record",
        "fault_kind": "OPERATIONAL",
        "sources": [FACT],
    }
    selected = [
        {"hypothesis": t, "reports": refs, "locations": [location]} for t in (target, second) if t
    ]
    return "save_diagnosis", {
        "kind": "CONCLUDE",
        "summary": "The closed state explains the missing entry.",
        **(selected[0] if second is None else {"selected": selected}),
        "sources": [FACT],
        "explains": [dict(symptom="symptom-1", reason="The observed state blocked the recorded operation.")],
    }


def feedback_from_wire(context, wire):
    """Join current feedback-index rows to their exact SDK tool-call receipts."""
    messages = wire["messages"]
    assistant_index = next(
        (index for index in range(len(messages) - 1, -1, -1)
         if messages[index]["role"] == "assistant" and messages[index].get("tool_calls")),
        None,
    )
    if assistant_index is None:
        return list(context["projection"]["feedback"])
    calls = messages[assistant_index]["tool_calls"]
    receipts = {
        message["tool_call_id"]: json.loads(message["content"])
        for message in messages[assistant_index + 1:]
        if message["role"] == "tool"
    }
    rows = []
    for row in context["projection"]["feedback"]:
        call_id = row.get("native_tool_call_id")
        if call_id is None and row.get("ordinal", -1) < len(calls):
            call = calls[row["ordinal"]]
            if call["function"]["name"] == row["name"]:
                call_id = call["id"]
        receipt = receipts.get(call_id)
        if row.get("native_tool_call_id") is not None:
            assert receipt is not None, f"Missing tool receipt for {call_id}"
        rows.append({**row, **receipt} if receipt is not None else row)
    return rows


async def diagnose(
    store,
    monkeypatch,
    respond,
    *,
    environment=None,
    root=GDA,
    menus=None,
    wire_reply=None,
    provider_options=None,
    case_id=CASE,
    submitted=None,
    output_spec=None,
    question="Destination 192.0.2.10 is unreachable from EXAMPLE.",
    **options,
):
    wires, errors = [], []

    async def upstream(request):
        body = json.loads(await request.aread())
        context = json.loads(body["messages"][-1]["content"])
        if "capability" not in context:
            actions = [("interpret_task", {})]
        else:
            wires.append(context)
            if submitted is not None:
                submitted.append(body)
            if menus is not None:
                menus.append({tool["function"]["name"] for tool in body["tools"]})
            try:
                # Let scripted agents read the indexed SDK tool messages. Preserve
                # both the original body and the captured context for wire assertions.
                rows = feedback_from_wire(context, body)
                view = {**context, "projection": {**context["projection"], "feedback": rows}}
                actions = respond(view)
                if isinstance(actions, httpx.Response):
                    return actions
            except Exception as error:
                errors.append(error)
                raise
        payload = {
            "id": "offline",
            "model": "mock",
            "object": "chat.completion",
            "created": 1,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"call-{index}",
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                            for index, (name, args) in enumerate(actions)
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        }
        if wire_reply and "capability" in context:
            try:
                wire_reply(context, payload)
            except Exception as error:
                errors.append(error)
                raise
        return httpx.Response(200, json=payload)

    class LocalClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(upstream)})

    monkeypatch.setattr(httpx, "AsyncClient", LocalClient)
    options.setdefault("allow_model_raw_output", True)
    app = VerificationCaseApplication(
        environment=environment or OfflineEnvironment(),
        domain_store=store,
        root=root,
        **options,
        model_factory=lambda trace, roles: OpenAIStructuredModel(
            trace,
            api_key="fixture-runtime-token-6c2a71-not-a-real-key",
            model=None,
            roles=roles,
            base_url="https://mock.invalid/v1",
            context_limit_tokens=8192,
            **{"provider_input_token_count": lambda messages, tools: 100, **(provider_options or {})},
        ),
    )
    try:
        result = await app.start(
            StartDiagnosisCommand(
                case_id=case_id,
                question=question,
                output_spec=output_spec,
            )
        )
    finally:
        if errors:
            raise errors[0]
    return result, wires


@pytest.mark.parametrize(
    "scenario",
    [
        "full",
        "partial",
        "provisional",
        "undetermined",
        "refuted",
        "missing",
        "wrong_target",
        "undelivered",
        "cancelled",
        "invalidated",
        "partial_sum",
        "uncovered_second",
        "conflict",
        "fabricated",
        "unauthorized",
        "not_independent",
        "stale",
    ],
)
async def test_real_production_review(scenario, tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "causal.db")
    preflight = scenario in {
        "partial", "partial_sum", "refuted", "conflict", "undetermined", "provisional",
        "stale", "wrong_target", "uncovered_second", "undelivered", "cancelled", "fabricated",
    }
    counts = Counter()
    targets, refs, submitted, claim_refs = [], [], [], []
    partial = scenario in {"partial", "partial_sum"}
    verdict = (
        scenario.upper() if scenario in {"provisional", "refuted", "undetermined"} else "SUPPORTED"
    )

    def evaluate(request_id, value, text):
        return "report", {
            "request_id": request_id,
            "coverage": "PARTIAL" if partial else "FULL_MECHANISM", "verdict": value,
            "reason": text, "references": [] if value == "UNDETERMINED" else list(claim_refs),
        }

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
        feedback = ctx["projection"]["feedback"]
        if cap == GDA:
            refs.extend(e["message"]["message_id"] for e in ctx["events"] if "verdict" in e.get("message",{}))
            if scenario in {"partial_sum", "conflict"} and n >= 4:
                n -= 1
            if n == 1:
                append_observation(store)
                hypotheses = [
                    {
                        "mechanism": "A closed state prevents the operation.",
                        "rationale": "The state record is decisive.",
                        "fault_targets": ["EXAMPLE"],
                    },
                ]
                if scenario in {"wrong_target", "uncovered_second"}:
                    hypotheses.append(
                        {
                            "mechanism": "A separate restriction also blocks access.",
                            "rationale": "An independent alternative.",
                            "fault_targets": ["EXAMPLE"],
                        }
                    )
                return [("update_hypothesis", {"hypotheses": hypotheses}), RECORD_SAMPLE]
            if n == 2:
                assert feedback[0]["status"] == "UPDATED", feedback
                assert feedback[1]["outcome"] == "EXECUTED", feedback
                assert feedback[1]["result"]["status"] == "RECORDED", feedback
                targets.extend(row["ref"] for row in feedback[0]["hypotheses"])
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "instruction": "Independently check this target.",
                            "hypothesis": targets[0],
                        },
                    ),
                    WAIT,
                ]
            if n == 3:
                if scenario == "not_independent":
                    [message] = [e["message"] for e in ctx["events"] if "message" in e]
                    assert message["primitive"] == "REPORT"
                    return [
                        evaluate(message["request_id"], "SUPPORTED", "Unverified self assessment."),
                        WAIT,
                    ]
                if scenario == "unauthorized":
                    return [WAIT]
                if scenario in {"partial_sum","conflict"} and len(refs)==1:
                    return [("request", {"receiver":HVA, "instruction":"Check another source.", "hypothesis":targets[0]}),WAIT]
                assert refs or scenario in {"undelivered","cancelled"}
                if scenario == "cancelled":
                    [request_id] = ctx["outbound"]
                    assert not refs
                    return [
                        proposal(targets[0], ["m:unconfirmed"]),
                        ("cancel_request", {"request_id": request_id}),
                    ]
                if scenario == "stale":
                    return [
                        (
                            "update_hypothesis",
                            {
                                "hypotheses": [{
                                    "ref": targets[0],
                                    "mechanism": "A lock keeps the service closed even after a restart.",
                                    "rationale": "Revised after receiving the report.",
                                }],
                            },
                        )
                    ]
                target = targets[-1] if scenario == "wrong_target" else targets[0]
                if scenario == "fabricated":
                    return [proposal(target, ["m:made-up"])]
                if scenario == "full":
                    action = proposal(target, refs)
                    del action[1]["reports"]
                    return [action]
                cited = refs[:1] if scenario == "conflict" else (refs or ["m:unconfirmed"])
                return [
                    proposal(
                        target,
                        cited,
                        second=(targets[-1] if scenario == "uncovered_second" else None),
                    )
                ]
            if scenario == "stale" and n == 4:
                assert feedback[0]["status"] == "UPDATED", feedback
                [updated] = feedback[0]["hypotheses"]
                new_ref = updated["ref"]
                assert new_ref != targets[0] and new_ref.endswith("@2")
                assert updated["outcome"] == "REVISED"
                reports = [
                    e["message"] for m in submitted[-1]["messages"][1:-1] if m["role"] == "user"
                    for e in json.loads(m["content"])["historical_events"]
                    if e.get("message", {}).get("primitive") == "REPORT"
                ]
                assert [m["message_id"] for m in reports] == refs
                assert reports[0]["hypothesis"] == targets[0]
                return [proposal(new_ref, refs)]
            if scenario == "stale":
                n -= 1
            if n == 4 and scenario not in {"not_independent", "unauthorized"}:
                if scenario in {"undelivered", "cancelled"}:
                    assert feedback[0]["reason_code"] == "RCA_REPORT_NOT_CITED_OR_DELIVERED"
                    if scenario == "undelivered":
                        assert ctx["outbound"], "Rejected proposal must preserve open requests"
                    return [WAIT]
                if preflight:
                    assert feedback[0]["outcome"] == "REJECTED", feedback
                    if scenario in {"refuted", "conflict"}:
                        [issue] = feedback[0]["result"]["errors"]
                        assert issue["field"] == "reports"
                        assert issue["conflicts"] == [
                            {"report": refs[-1], "verdict": "REFUTED", "target": targets[0]}
                        ]
                    if scenario == "stale":
                        [issue] = feedback[0]["result"]["errors"]
                        assert issue["report_targets"] == [targets[0]]
                        assert issue["target"].endswith("@2") and issue["reference"] == refs[0]
                    return [WAIT]
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                with store.transaction(write=False) as tx:
                    assert tx.get(CASE).status == CaseStatus.RUNNING
                    assert tx.saved_result(CASE, feedback[0]["result"])
                if scenario == "invalidated":
                    with store.transaction() as tx:
                        tx.record(CASE, kind="runtime_epochs", config_epoch="next", state_epoch="state")
                return [
                    (
                        "finish_diagnosis",
                        {
                            "note": "Conclude from the observed state.",
                            "results": [feedback[0]["result"]],
                        },
                    ),
                ]
            if n == 5 and not preflight and scenario not in {"not_independent", "unauthorized"}:
                assert feedback[0]["outcome"] == "REJECTED", feedback
                assert feedback[0]["status"] == "FAILED", feedback
            return [WAIT]

        if scenario == "cancelled" and n == 4:
            assert cap == HVA and not ctx["inbound"]
            [notice] = ctx["events"]
            assert notice["system"]["outcome"] == "CANCELLED"
            request_id = notice["system"]["request_id"]
            return [
                ("report", {"request_id": request_id, "reason": "Too late.", "references": refs}),
                evaluate(request_id, verdict, "New assessment after cancellation."),
                WAIT,
            ]
        assert cap == HVA and ctx["inbound"]
        if n == 1:
            assert ctx["events"][0]["message"]["hypothesis"] == targets[0]
            if scenario == "missing":
                return [
                    ("report", {"request_id": ctx["inbound"][0], "reason": "Assessment omitted."}),
                    RECORD_SAMPLE,
                ]
            return [RECORD_SAMPLE]
        if n == 2:
            if scenario == "missing":
                assert feedback[0]["reason_code"] == "COVERAGE_REQUIRED"
            return [("update_claim", {"claims": [{"statement": "The state is closed.", "sources": [FACT]}]})]
        if n == 3:
            assert feedback[0]["status"] == "RECORDED", feedback
            assert len(feedback[0]["claims"]) == 1, feedback
            claim_refs.append(feedback[0]["claims"][0])
            [request_id] = ctx["inbound"]
            first = evaluate(
                request_id, verdict, "The state was closed, preventing this operation.",
            )
            if scenario == "unauthorized":
                first[1]["references"] = ["ev:foreign:secret"]
            if scenario in {"undelivered", "cancelled"}:
                return [("inform", {"receiver": GDA, "note": "Progress only."}), WAIT]
            return [first, WAIT]
        if scenario == "unauthorized":
            assert feedback[0]["reason_code"] == "REPORT_EVIDENCE_DENIED", feedback
            return [WAIT]
        if n == 4 and scenario in {"partial_sum","conflict"}:
            return [evaluate(ctx["inbound"][0], "REFUTED" if scenario == "conflict" else "SUPPORTED",
                             "Another observation on the premise."), WAIT]
        return [WAIT]

    result, wires = await diagnose(store, monkeypatch, respond, submitted=submitted)
    for wire in submitted:
        menu = {tool["function"]["name"] for tool in wire["tools"]}
        assert not {"read_cli", "read_network_state", "list_commands"} & menu
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        case = tx.get(CASE)
        log = tx.diagnosis_events(CASE)
        root = tx.execution(CASE)[0]
        assert not tx.relations(CASE)
        assert case.diagnosis_result == result.diagnosis_result
        reviews = list(formal_reports(tx, CASE))
        actions = [e for e in log if e["kind"] == "action"]
        assert [e["message_id"] for e in reviews] == refs
        assert len(wires) == len([e for e in log if e["kind"] == "invoked"])
        if scenario == "not_independent":
            assert any(
                e["name"] == "report"
                and e["actor"] == root
                and e["outcome"] == "REJECTED"
                for e in actions
            )
        elif scenario == "unauthorized":
            assert not reviews and any(e["name"] == "report" and e["outcome"]=="REJECTED" for e in actions)
        else:
            assert all(
                (ref in dict(delivered_messages(tx, CASE, root))) == (scenario not in {"undelivered", "cancelled"})
                for ref in refs
            )
            if preflight:
                assert not any(e["kind"] == "result_proposed" for e in log)
                assert not any(e["name"] == "finish_diagnosis" for e in actions)
            [finish] = [e for e in actions if e["name"] == ("save_diagnosis" if preflight else "finish_diagnosis")]
            assert finish["outcome"] == (
                "ACCEPTED" if scenario in {"full", "missing"} else "REJECTED"
            ), finish
        if scenario == "cancelled":
            assert not reviews
            [closed] = [e for e in log if e["kind"] == "closed"]
            assert closed["outcome"] == "CANCELLED"
            assert [e.get("reason_code") for e in actions if e["name"] == "report"] == ["REQUEST_CLOSED"] * 2
        if scenario in {"full", "missing"}:
            assert case.status == CaseStatus.COMPLETED
            assert tuple(ref for row in case.diagnosis_result.results for refs in row.reports.values() for ref in refs) == tuple(refs)
            assert case.diagnosis_result.evidence_ids == (FACT,)
            if scenario=="full":
                deliveries = {e["actor"]:e["turn"] for e in log if FACT in e.get("raw_spans",())}
                assert len(deliveries) == len(set(deliveries.values())) == 2
                assert [s.span_id for s in tx.spans(CASE)] == [FACT]
        else:
            assert case.status == CaseStatus.STOPPED and case.diagnosis_result is None


async def test_two_claims_bind_one_confirmed_span_after_replay(tmp_path, monkeypatch):
    from anthill.reasoning.tools import recover_cognition

    store = SQLiteDomainStore(tmp_path / "shared.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{"mechanism": "A local condition blocks the operation."}]})]
            if n == 2:
                request = {"receiver": HVA, "hypothesis": "H1", "references": [FACT]}
                return [("request", request), WAIT]
            return [WAIT]
        assert role == HVA
        if n == 1:
            assert FACT in ctx["projection"]["material_refs"]
            return [("update_claim", {"claims": [
                {"statement":"The sample shows closed state.","sources":["E1"]},
                {"statement":"The sample identifies a state field.","sources":["E1"]},
            ]})]
        return [WAIT]

    _, wires = await diagnose(store,monkeypatch,respond)
    assert all("source_revision" not in wire["projection"] for wire in wires)
    assert "blob_digest" not in json.dumps(wires) and "receipt_id" not in json.dumps(wires)
    with SQLiteDomainStore(store.path,read_only=True).transaction(write=False) as tx:
        graph = recover_cognition(tx,CASE)["T0"]
        assert len(graph.claims) == 2
        assert {claim.producer.role for claim in graph.claims.values()} == {HVA}
        assert {edge.target.ref for edge in graph.relations if edge.source.ref == "E1"} == set(graph.claims)
        assert len({edge.citation_receipt_ids for edge in graph.relations}) == 1
        assert [s.span_id for s in tx.spans(CASE)] == ["E1"]


# A real saved candidate and a non-conclusive independent answer for lifecycle tests.
CANDIDATE = ("record_hypotheses", {"hypotheses": [{"mechanism": "A local condition blocks the operation."}]})


def inconclusive(request_id, reason):
    return "report", {"request_id": request_id, "coverage": "PARTIAL",
                      "verdict": "UNDETERMINED", "reason": reason}
