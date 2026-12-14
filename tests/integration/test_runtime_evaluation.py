"""Authority checks through the production Case, SDK transport and on-disk journal."""

import json
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from anthill.case.application import VerificationCaseApplication
from anthill.case.commands import StartDiagnosisCommand
from anthill.case.records import CaseStatus
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.evidence.status import EvidenceOrigin
from anthill.host.report_authority import evaluation_delivered
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest

CASE = "case:independent"
GDA = "diagnosis.general"
HVA = "diagnosis.verifier"
FACT = "ev:sample:state"
WAIT = ("wait", {})
INSPECT = ("inspect_evidence", {"ref": FACT})


class OfflineEnvironment:
    topology = SimpleNamespace(
        lab_name="records",
        devices=frozenset({"EXAMPLE"}),
        device_capabilities={},
    )
    inventory_source_ref = "inventory:offline"
    snapshot = None

    async def connect(self):
        return self

    def with_raw_outputs(self, outputs):
        return self

    def gateway(self, **kwargs):
        raise AssertionError("Fixture has no physical gateway")


def append_observation(store, fact=FACT, *, epochs=None):
    """Only source data is pre-recorded. No request, judgment, subject or receipt is seeded."""
    now = datetime.now(UTC)
    with store.transaction() as tx:
        operations = tx.get(CASE).task.allowed_operations
        operation = sorted(op for op in operations if op != "READ_CLI" and "CONFIG" not in op)[0]
        sample = fact.split(":")[1]
        request = ReadRequest(
            request_id=f"source:{sample}", case_id=CASE, device="EXAMPLE", operation=operation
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
            payload=epochs or {},
        )
        tx.append_observation(source)
        tx.append_evidence(
            EvidenceRecord(
                evidence_id=fact,
                observation_id=sample,
                case_id=CASE,
                subject_key="EXAMPLE/status",
                fact={"kind": "sample-status", "open": False},
                coverage=Coverage(
                    domain="EXAMPLE/state", completeness="COMPLETE", negative_proof="CLOSED_WORLD"
                ),
                version=VersionAnchor(observed_at=now, **(epochs or {})),
                origin=EvidenceOrigin.OBSERVED_STATE,
                parser_version="fixture",
            )
        )


def proposal(target, refs, *, second=None):
    anchor = {
        "device": "EXAMPLE",
        "object": "state record",
        "entry": "closed",
        "kind": "NON_CONFIGURATION",
        "evidence": FACT,
    }
    selected = [
        {"hypothesis": t, "evaluations": refs, "anchors": [anchor]} for t in (target, second) if t
    ]
    return "propose_result", {
        "kind": "CONCLUDE",
        "summary": "The closed state explains the missing entry.",
        "selected": selected,
        "basis": [FACT],
        "explained_symptoms": [dict(symptom="symptom-1",explanation="The observed state blocked the recorded operation.",hypotheses=[row["hypothesis"] for row in selected])],
    }


def feedback_from_wire(context, wire):
    """Read tool results through their single SDK channel, leaving the wire untouched."""
    native = {
        row["tool_call_id"]: json.loads(row["content"])
        for row in wire["messages"] if row["role"] == "tool"
    }
    return [
        native[row["native_tool_call_id"]] if "native_tool_call_id" in row else row
        for row in context["workbench"]["feedback"]
    ]


def visible_text_from_wire(context, wire, material_ref):
    """Find exact delivered text in the wire, never in the backend or archive."""
    candidates = list(context["workbench"].get("evidence_working_set", ()))
    candidates.extend(json.loads(row["content"]).get("result") for row in wire["messages"] if row["role"] == "tool")
    texts = {row["text"] for row in candidates if isinstance(row, dict)
             and (row.get("material_ref") or row.get("evidence_ref")) == material_ref
             and isinstance(row.get("text"), str)}
    assert len(texts) == 1, f"expected one version of text for {material_ref}, found {len(texts)}"
    return texts.pop()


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
                actions = respond(context)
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
    options.setdefault("workbench_enabled", True)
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
            **(provider_options or {}),
        ),
    )
    try:
        result = await app.start(
            StartDiagnosisCommand(
                case_id=case_id,
                scenario_id="offline",
                question=question,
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
async def test_real_production_evaluation(scenario, tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "causal.db")
    preflight = scenario in {
        "partial", "partial_sum", "refuted", "conflict", "undetermined", "provisional",
        "stale", "wrong_target", "uncovered_second", "undelivered", "cancelled", "fabricated",
    }
    counts = Counter()
    targets, refs, submitted = [], [], []
    partial = scenario in {"partial", "partial_sum"}
    verdict = (
        scenario.upper() if scenario in {"provisional", "refuted", "undetermined"} else "SUPPORTED"
    )

    def evaluate(request_id, value, text):
        return "evaluate_independently", {
            "request_id": request_id,
            "evaluation": {
                "target_ref": targets[0],
                "coverage": "PARTIAL" if partial else "FULL_MECHANISM",
                "verdict": value,
                "content": text,
                "references": [] if value == "UNDETERMINED" else [FACT],
            },
        }

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
        feedback = ctx["workbench"]["feedback"]
        if cap == GDA:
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
                return [("propose_hypotheses", {"hypotheses": hypotheses}), INSPECT]
            if n == 2:
                assert feedback[0]["outcome"] == feedback[1]["outcome"] == "EXECUTED", feedback
                targets.extend(feedback[0]["result"]["hypotheses"])
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": "Independently check this target.",
                            "references": [targets[0]],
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
                assert refs and len(ctx["events"]) == 1, ctx["events"]
                if scenario == "cancelled":
                    [request_id] = ctx["outbound"]
                    assert not ctx["workbench"]["evaluations"]
                    return [proposal(targets[0], refs), ("cancel", {"request_id": request_id})]
                if scenario == "stale":
                    return [
                        (
                            "revise_hypothesis",
                            {
                                "ref": targets[0],
                                "mechanism": "A lock keeps the service closed even after a restart.",
                                "rationale": "Revised after receiving the report.",
                            },
                        )
                    ]
                target = targets[-1] if scenario == "wrong_target" else targets[0]
                if scenario == "fabricated":
                    return [proposal(target, ["v:made-up"])]
                cited = refs[:1] if scenario == "conflict" else refs
                return [
                    proposal(
                        target,
                        cited,
                        second=(targets[-1] if scenario == "uncovered_second" else None),
                    )
                ]
            if scenario == "stale" and n == 4:
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                [new_ref] = feedback[0]["result"]["hypotheses"]
                assert new_ref != targets[0] and new_ref.endswith("@2")
                reports = [
                    e["message"] for m in submitted[-1]["messages"][1:-1] if m["role"] == "user"
                    for e in json.loads(m["content"])["historical_events"]
                    if e.get("message", {}).get("primitive") == "REPORT"
                ]
                assert [m["references"] for m in reports] == [refs]
                assert ctx["workbench"]["evaluations"][0]["target_ref"] == targets[0]
                return [proposal(new_ref, refs)]
            if scenario == "stale":
                n -= 1
            if n == 4 and scenario not in {"not_independent", "unauthorized"}:
                if scenario in {"undelivered", "cancelled"}:
                    assert feedback[0]["reason_code"] == "RCA_EVALUATION_NOT_CITED_OR_DELIVERED"
                    if scenario == "undelivered":
                        assert ctx["outbound"], "Rejected proposal must preserve open requests"
                    return [WAIT]
                if preflight:
                    assert feedback[0]["outcome"] == "REJECTED", feedback
                    return [WAIT]
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                if scenario == "invalidated":
                    with store.transaction() as tx:
                        tx.mark_evidence_invalid(CASE, FACT, "source withdrawn")
                return [
                    (
                        "finish",
                        {
                            "content": "Conclude from the observed state.",
                            "references": [feedback[0]["result"]],
                        },
                    ),
                    WAIT,
                ]
            if n == 5 and not preflight and scenario not in {"not_independent", "unauthorized"}:
                assert feedback[0]["outcome"] == "REJECTED", feedback
            return [WAIT]

        if scenario == "cancelled" and n == 4:
            assert cap == HVA and not ctx["inbound"]
            [notice] = ctx["events"]
            assert notice["system"]["outcome"] == "CANCELLED"
            request_id = notice["system"]["request_id"]
            return [
                ("report", {"request_id": request_id, "content": "Too late.", "references": refs}),
                evaluate(request_id, verdict, "New assessment after cancellation."),
                WAIT,
            ]
        assert cap == HVA and ctx["inbound"]
        if n == 1:
            assert ctx["events"][0]["message"]["references"] == [targets[0]]
            if scenario == "missing":
                return [
                    ("report", {"request_id": ctx["inbound"][0], "content": "Assessment omitted."}),
                    INSPECT,
                ]
            return [INSPECT]
        if n == 2:
            if scenario == "missing":
                assert feedback[0]["reason_code"] == "REPORT_EVALUATION_REQUIRED"
            [request_id] = ctx["inbound"]
            first = evaluate(
                request_id, verdict, "The state was closed, preventing this operation.",
            )
            if scenario == "unauthorized":
                first[1]["evaluation"]["references"] = ["ev:foreign:secret"]
            if scenario == "partial_sum":
                return [
                    first, evaluate(request_id, "SUPPORTED", "The second local condition was present."),
                ]
            if scenario == "conflict":
                return [
                    first,
                    evaluate(request_id, "REFUTED", "A contrary state conflicts with that account."),
                ]
            return [first]
        if n == 3:
            if scenario == "unauthorized":
                assert feedback[0]["reason_code"] == "EVALUATION_EVIDENCE_DENIED", feedback
                return [WAIT]
            assert all(e["outcome"] == "EXECUTED" for e in feedback), feedback
            refs.extend(e["result"]["evaluation_ref"] for e in feedback)
            if scenario in {"undelivered", "cancelled"}:
                return [("inform", {"receiver": GDA, "content": "Progress only."}), WAIT]
            return [
                (
                    "report",
                    {
                        "request_id": ctx["inbound"][0],
                        "content": "Review complete.",
                        "references": refs,
                    },
                ),
                WAIT,
            ]
        raise AssertionError(feedback)

    result, wires = await diagnose(store, monkeypatch, respond, submitted=submitted)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        case = tx.get(CASE)
        log = tx.diagnosis_events(CASE)
        root = tx.execution(CASE)[0]
        assert not tx.relations(CASE)
        assert case.diagnosis_result == result.diagnosis_result
        reviews = [e for e in log if e["kind"] == "independent_evaluation"]
        actions = [e for e in log if e["kind"] == "action"]
        assert [e["ref"] for e in reviews] == refs
        assert len(wires) == len([e for e in log if e["kind"] == "invoked"])
        if scenario == "not_independent":
            assert any(
                e["name"] == "evaluate_independently"
                and e["actor"] == root
                and e["outcome"] == "REJECTED"
                for e in actions
            )
        elif scenario == "unauthorized":
            assert not reviews and not any(e["name"] == "report" for e in actions)
        else:
            assert all(
                evaluation_delivered(tx, CASE, root, ref) == (scenario not in {"undelivered", "cancelled"})
                for ref in refs
            )
            if preflight:
                assert not any(e["kind"] == "result_proposed" for e in log)
                assert not any(e["name"] == "finish" for e in actions)
            [finish] = [e for e in actions if e["name"] == ("propose_result" if preflight else "finish")]
            assert finish["outcome"] == (
                "ACCEPTED" if scenario in {"full", "missing"} else "REJECTED"
            ), finish
        if scenario == "cancelled":
            [review] = reviews
            [closed] = [e for e in log if e["kind"] == "closed"]
            assert closed["request_id"] == review["request_id"] and closed["outcome"] == "CANCELLED"
            assert [e.get("reason_code") for e in actions if e["name"] == "report"] == ["REQUEST_CLOSED"]
            assert [e.get("reason_code") for e in actions if e["name"] == "evaluate_independently"] == [
                None, "EVALUATION_REQUIRES_FORMAL_REQUEST",
            ]
        if scenario in {"full", "missing"}:
            assert case.status == CaseStatus.COMPLETED
            assert case.diagnosis_result.proposal.evaluation_refs == tuple(refs)
            assert case.diagnosis_result.evidence_ids == (FACT,)
        else:
            assert case.status == CaseStatus.STOPPED and case.diagnosis_result is None
