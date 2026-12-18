"""Retain normalized evidence from every successful read in one native observation batch."""

import asyncio
import json
import socket
import sys
from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import httpx
import openai
import pytest
from test_ctbench_indexed_evidence import CAPTURE, COMMAND, DEVICE, QUESTION, response

from anthill.case.orchestration import context_projector
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench.case import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.topology_query import TopologySelection
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import run_case

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX private Scoping archive")
RAW_COMMAND = "display memory"


class MixedCapture:
    def __init__(self):
        self.reads = []

    async def request(self, route, params=None):
        if route.endswith("/health"):
            payload = {"status": "ok"}
        elif route.endswith("/get_devices_list"):
            payload = {
                "status": "success",
                "question_id": 999,
                "devices": [DEVICE],
                "device_count": 1,
            }
        else:
            selected = params.get("command")
            assert params == {"question_number": 999, "device_name": DEVICE, "command": selected}
            assert selected in {COMMAND, RAW_COMMAND}
            self.reads.append(selected)
            payload = {
                "status": "success",
                "device_name": DEVICE,
                "command_executed": selected,
                "result": CAPTURE if selected == COMMAND else "LOCAL_UNSUPPORTED_CAPTURE",
            }
        return HTTPReply(200, json.dumps(payload).encode())


def observe_batch(commands):
    container = response(None, {}).json()
    choice = container["choices"][0]
    choice["finish_reason"] = "tool_calls"
    choice["message"]["content"] = None
    choice["message"]["tool_calls"] = [
        {
            "id": "fixture-" + uuid4().hex[:12],
            "type": "function",
            "function": {
                "name": "observe",
                "arguments": json.dumps(
                    {
                        "device": DEVICE,
                        "command": command,
                        "purpose": "Read one independent local field.",
                    }
                ),
            },
        }
        for command in commands
    ]
    return httpx.Response(200, json=container)


@pytest.mark.parametrize(
    "variant",
    [
        "typed_first", "typed_last", "raw_citation", "terminal_citation",
        "stale_batch", "foreign_batch", "old_loss",
    ],
)
def test_actual_sdk_mixed_observe_batch_delivers_only_current_own_facts(
    tmp_path, monkeypatch, variant
):
    def deny(*_args, **_kwargs):
        pytest.fail("fixture must not connect to any network")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    original = context_projector.build_context_pack
    pack = context_projector.DiagnosisContextProjector.pack

    def no_graph(**kwargs):
        if kwargs.get("include_current_cli_facts"):
            # Independent shown-topology fallback must not hide a batching defect.
            kwargs["relation_projection"] = TopologySelection(())
            if variant == "old_loss":
                kwargs["batch_cli_fact_refs"] = ()
        return original(**kwargs)

    def alter_batch(self, goal=None, **kwargs):
        batch = self.session.observe_batch
        if goal is None and batch is not None and variant == "stale_batch":
            self.session.observe_batch = replace(batch, task_revision=-1)
        if goal is None and batch is not None and variant == "foreign_batch":
            self.session.observe_batch = replace(batch, case_id="other-synthetic-case")
        return pack(self, goal, **kwargs)

    monkeypatch.setattr(context_projector, "build_context_pack", no_graph)
    monkeypatch.setattr(context_projector.DiagnosisContextProjector, "pack", alter_batch)
    case = CTBenchCase(999, str(uuid4()), QUESTION)
    capture = MixedCapture()
    if variant == "terminal_citation":
        original_stop = ProgressAndStallTracker.required_stop

        def required_stop(tracker):
            # Exercise native settlement immediately after the mixed read,
            # without changing the evidence policy or spending model turns.
            return "SUPERVISOR_TURN_LIMIT" if len(capture.reads) == 2 else original_stop(tracker)

        monkeypatch.setattr(ProgressAndStallTracker, "required_stop", required_stop)
    commands = (RAW_COMMAND, COMMAND) if variant == "typed_last" else (COMMAND, RAW_COMMAND)
    environment = CTBenchEnvironment(
        capture,
        999,
        {DEVICE: commands},
        legacy_q1_fixture=False,
        observed_platforms={DEVICE: PLATFORM},
    )
    store = SQLiteDomainStore(tmp_path / "fixture.sqlite3")
    problems, submitted = [], []
    state = {}
    general_turns = 0

    def handler(request):
        nonlocal general_turns
        assert request.url.host == "fixture.invalid"
        assert not any(
            token in request.content
            for token in (
                b"LOCAL_CAPTURE_MARKER",
                b"LOCAL_UNSUPPORTED_CAPTURE",
            )
        )
        body = json.loads(request.content)
        sysmsg = body["messages"][0]["content"]
        current = json.loads(body["messages"][-1]["content"])
        if not body.get("tools"):
            return response(
                None,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "fixture",
                                "description": "Check one interface",
                                "object_hints": [DEVICE],
                            }
                        ]
                    },
                    "seed_hints": [DEVICE],
                },
            )
        if sysmsg.startswith("# Scoping Agent"):
            return response("handoff", {"summary": "Check the local snapshot."})
        assert sysmsg.startswith("# General Diagnosis Agent")
        general_turns += 1
        if general_turns == 1:
            assert "raw capture ID" not in current.get("required_next_action", "")
            return observe_batch(commands)
        if variant == "terminal_citation":
            assert current["execution_phase"] == "TERMINAL_ONLY"
            assert current["available_tools"] == ["respond"]
            assert [tool["function"]["name"] for tool in body["tools"]] == ["respond"]
            guidance = current["required_next_action"]
            assert "No current hypothesis is registered" not in guidance
            assert all(key in guidance for key in (
                "evidence_summary", "evidence_catalog", "read_feedback.evidence_refs",
                "scoping_result.evidence_refs", "raw capture ID", "topology version_ref",
                "span: evidence_ref", "claim:", "selected[].reports", "reports for partial",
            ))
            view = current["context_pack"]
            [fact] = [row for row in view["evidence_summary"] if row["fact"].get("kind") == FACT]
            typed = fact["evidence_id"]
            if general_turns == 2:
                read_refs = set(view["read_feedback"]["evidence_refs"])
                [raw] = [
                    row["evidence_id"]
                    for row in view["evidence_catalog"]
                    if row["content_kind"] == "RAW_CAPTURE" and row["evidence_id"] in read_refs
                ]
                assert raw != typed
                state.update(raw=raw, fact=fact)
                basis = [typed, raw]
            else:
                assert general_turns == 3
                assert current["admission_feedback"]["code"] == "EVIDENCE_NOT_DELIVERED"
                assert current["settlement"]["correction_turn"] is True
                assert state["fact"] == fact
                basis = [typed]
            submitted.append(basis)
            return response("respond", {
                "decision": "partial",
                "summary": "One local state is established.",
                "basis": basis,
                "unresolved": ["The comparison condition remains unobserved."],
            })
        if general_turns > 2:
            return response("respond", {"decision": "abstain", "summary": "No citable basis."})
        assert capture.reads == list(commands)
        view = current["context_pack"]
        facts = [row for row in view.get("evidence_summary", []) if row["fact"].get("kind") == FACT]
        allowed = variant in {"typed_first", "typed_last", "raw_citation"}
        assert bool(facts) == allowed
        if allowed:
            [state["fact"]] = facts
        if variant == "raw_citation":
            ref = next(
                row["evidence_id"]
                for row in view["evidence_catalog"]
                if row["content_kind"] == "RAW_CAPTURE"
            )
        elif allowed:
            ref = state["fact"]["evidence_id"]
        else:
            # Deliberately attempt the existing but withheld fact in rejection controls.
            with store.transaction(write=False) as tx:
                [case_id] = tx.case_ids()
                [row] = [row for row in tx.evidence(case_id) if row.fact.get("kind") == FACT]
            ref = row.evidence_id
        submitted.append(ref)
        return response(
            "respond",
            {
                "decision": "partial",
                "summary": "One local state is observed.",
                "basis": [ref],
                "unresolved": ["A different condition remains unobserved."],
            },
        )

    def checked(request):
        try:
            return handler(request)
        except Exception as exc:
            problems.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kwargs: sdk(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(checked))
        ),
    )
    result = asyncio.run(
        run_case(
            case,
            environment,
            store,
            lambda trace: OpenAIStructuredModel(
                trace,
                api_key="fixture-local-no-credential",
                base_url="https://fixture.invalid/v1",
                model="fixture",
                deepseek_thinking=False,
            ),
        )
    )
    if problems:
        raise problems[0]
    assert capture.reads == list(commands)
    if variant == "terminal_citation":
        typed = state["fact"]["evidence_id"]
        assert submitted == [[typed, state["raw"]], [typed]]
        with store.transaction(write=False) as tx:
            [case_id] = tx.case_ids()
            [raw] = [row for row in tx.evidence(case_id) if row.evidence_id == state["raw"]]
            assert raw.fact["kind"] == "raw_cli"
        accepted = [
            item
            for e in result.diagnosis_trace
            if e["kind"] == "model_response_acknowledged"
            and e["payload"]["role"] == "diagnosis.general"
            for item in e["payload"]["reference_identities"]
            if item["layer"] == "normalized_evidence"
        ]
        assert {item["ref"] for item in accepted} == {typed}
        assert {item["content_sha256"] for item in accepted} == {
            sha256(
                json.dumps(state["fact"], sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
        }
        assert result.diagnostic_decision == "partial"
        assert result.diagnosis_result is not None
        assert result.diagnosis_result.evidence_ids == (typed,)
        return
    [ref] = submitted
    receipts = [
        item
        for e in result.diagnosis_trace
        if e["kind"] == "model_response_acknowledged"
        and e["payload"]["role"] == "diagnosis.general"
        for item in e["payload"]["reference_identities"]
        if item["ref"] == ref and item["layer"] == "normalized_evidence"
    ]
    issues = [
        e["payload"]["admission_issue"]["code"]
        for e in result.diagnosis_trace
        if e["kind"] == "diagnosis_turn_rejected"
    ]
    if variant in {"typed_first", "typed_last"}:
        assert result.diagnostic_decision == "partial" and not issues
        [receipt] = receipts
        row = state["fact"]
        assert (
            receipt["content_sha256"]
            == sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        )
        with store.transaction(write=False) as tx:
            [case_id] = tx.case_ids()
            [sealed] = [item for item in tx.evidence(case_id) if item.evidence_id == ref]
        assert row["fact"] == sealed.fact
        assert row["observation_id"] == receipt["observation_id"] == sealed.observation_id
        assert sealed.fact["stdout_digest"] == sha256(CAPTURE.encode()).hexdigest()
    else:
        assert result.diagnostic_decision == "abstain"
        assert "EVIDENCE_NOT_DELIVERED" in issues and not receipts
