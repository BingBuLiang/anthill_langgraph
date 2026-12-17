"""Cross-role evidence must travel in a report, not via archive pointers or hidden answer data."""

import asyncio
import json
import socket
import sys
from hashlib import sha256
from uuid import uuid4

import httpx
import openai
import pytest
from test_ctbench_indexed_evidence import (
    COMMAND,
    DEVICE,
    QUESTION,
    LocalCapture,
    dictionaries,
    response,
)

from anthill.case.orchestration import context_projector
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench.case import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import run_case

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX private Scoping archive")


@pytest.mark.parametrize("handoff", [False, True], ids=["pointer-only", "with-fact"])
def test_report_handoff_reaches_recipient_on_actual_wire(tmp_path, monkeypatch, handoff):
    """Disable first-party summaries in *both* arms to isolate the report evidence channel."""

    def no_network(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    original = context_projector.build_context_pack

    def omit_direct(**kwargs):
        kwargs["include_current_cli_facts"] = False
        return original(**kwargs)

    monkeypatch.setattr(context_projector, "build_context_pack", omit_direct)
    if not handoff:
        monkeypatch.setattr(
            context_projector, "project_report_facts", lambda session, rows, reports: rows
        )

    case = CTBenchCase(999, str(uuid4()), QUESTION)
    capture = LocalCapture()
    env = CTBenchEnvironment(
        capture,
        999,
        {DEVICE: (COMMAND,)},
        legacy_q1_fixture=False,
        observed_platforms={DEVICE: PLATFORM},
    )
    store = SQLiteDomainStore(tmp_path / "fixture.sqlite3")
    steps, gda_facts, attempts, problems = [], [], [], []
    state = {}
    wire_rows = {"diagnosis.verifier": {}, "diagnosis.general": {}}

    def remember(role, row):
        # A receipt hashes the serialized *summary*, whose envelope may differ by role.
        digest = sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        wire_rows[role][digest] = row

    def mock(request):
        assert (
            request.url.host == "fixture.invalid" and b"LOCAL_CAPTURE_MARKER" not in request.content
        )
        packet = json.loads(request.content)
        current = json.loads(packet["messages"][-1]["content"])
        sysmsg = packet["messages"][0]["content"]
        rows = list(dictionaries(packet["messages"][1:]))
        tools = {t["function"]["name"] for t in packet.get("tools", [])}

        def act(role, tool, args):
            steps.append((role, tool))
            return response(tool, args)

        if not tools:
            return response(
                None,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "dummy",
                                "description": "Check local state",
                                "object_hints": [DEVICE],
                            }
                        ]
                    },
                    "seed_hints": [DEVICE],
                },
            )
        if sysmsg.startswith("# Scoping Agent"):
            return act("scope", "handoff", {"summary": "Inspect a local interface."})
        if sysmsg.startswith("# Hypothesis Verification Agent"):
            typed = next(
                (
                    r
                    for r in rows
                    if (r.get("fact") or {}).get("kind") == FACT and r.get("evidence_id")
                ),
                None,
            )
            if typed:
                state["verifier_ref"] = typed["evidence_id"]
                remember("diagnosis.verifier", typed)
                return act(
                    "verify",
                    "report",
                    {
                        "status": "SUPPORTED",
                        "basis_refs": [typed["evidence_id"]],
                        "rationale": "This local interface is up; the path is unverified.",
                    },
                )
            if ("verify", "observe") not in steps:
                return act(
                    "verify",
                    "observe",
                    {
                        "device": DEVICE,
                        "command": COMMAND,
                        "purpose": "Inspect the local reported interface state.",
                    },
                )
            obs = next(
                (r["observation_id"] for r in reversed(rows) if r.get("observation_id")), None
            )
            assert obs and ("verify", "look") not in steps, (
                "verifier did not receive the expected observation",
                steps,
            )
            return act(
                "verify",
                "look",
                {"request": {"operation": "recall", "target": {"kind": "observation", "ref": obs}}},
            )

        assert sysmsg.startswith("# General Diagnosis Agent")
        ref = state.get("verifier_ref")
        view = current.get("context_pack", {})
        if ("general", "hypothesize") not in steps:
            return act(
                "general",
                "hypothesize",
                {
                    "hypotheses": [
                        {
                            "mechanism": "The local interface is operational.",
                            "rationale": "Test this local observation independently.",
                            "fault_targets": [DEVICE],
                        }
                    ]
                },
            )
        hyp = next(
            (
                r["version_ref"]
                for r in reversed(rows)
                if str(r.get("version_ref", "")).startswith("hyp:")
            ),
            None,
        )
        if ("general", "verify") not in steps:
            assert hyp
            return act(
                "general",
                "verify",
                {
                    "target_hypotheses": [hyp],
                    "coverage": "full_mechanism",
                    "purpose": "challenge",
                    "focus_devices": [DEVICE],
                    "question": "Is the local interface operational?",
                    "rationale": "Check local state without assuming a path.",
                },
            )
        reports = [
            r for r in rows if ref and ref in (r.get("basis_refs") or ()) and r.get("report_ref")
        ]
        matching = [
            r
            for r in view.get("evidence_summary", [])
            if r.get("evidence_id") == ref and (r.get("fact") or {}).get("kind") == FACT
        ]
        if matching:
            gda_facts.append(ref)
            for row in matching:
                remember("diagnosis.general", row)
        if reports and ("general", "look") not in steps:
            # Recall the report, not the underlying observation.
            return act(
                "general",
                "look",
                {
                    "request": {
                        "operation": "recall",
                        "target": {"kind": "cognition", "ref": reports[-1]["report_ref"]},
                    }
                },
            )
        if reports and not attempts:
            attempts.append(ref)
            return act(
                "general",
                "respond",
                {
                    "decision": "partial",
                    "basis": [ref],
                    "summary": "One local observation is established.",
                    "unresolved": ["Remote interface."],
                },
            )
        if not reports and not attempts:
            indices = [r for r in rows if isinstance(r.get("report_ref"), str)]
            assert indices and steps.count(("general", "look")) < 2, (
                "no report returned by Host",
                steps,
            )
            return act(
                "general",
                "look",
                {
                    "request": {
                        "operation": "recall",
                        "target": {"kind": "cognition", "ref": indices[-1]["report_ref"]},
                    }
                },
            )
        return act(
            "general",
            "respond",
            {"decision": "abstain", "summary": "No confirmed fact is available."},
        )

    def checked(request):
        try:
            return mock(request)
        except Exception as error:
            problems.append(error)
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
            env,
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
    assert len(attempts) == 1 and capture.count == 1, (steps, result.termination)
    ref = attempts[0]
    receipts = [
        (e["payload"]["role"], item)
        for e in result.diagnosis_trace
        if e["kind"] == "model_response_acknowledged"
        for item in e["payload"]["reference_identities"]
        if item["layer"] == "normalized_evidence" and item["ref"] == ref
    ]
    assert any(role == "diagnosis.verifier" for role, _ in receipts)
    assert bool(gda_facts) == handoff
    assert any(role == "diagnosis.general" for role, _ in receipts) == handoff
    issues = [
        e["payload"]["admission_issue"]["code"]
        for e in result.diagnosis_trace
        if e["kind"] == "diagnosis_turn_rejected"
    ]
    if handoff:
        assert result.diagnostic_decision == "partial" and "EVIDENCE_NOT_DELIVERED" not in issues, (
            steps,
            issues,
        )
        # The returned fact must be byte-for-byte equivalent as an object to the sealed
        # fact in this fixture's ledger, and received under the same observation/epochs.
        with store.transaction(write=False) as tx:
            [case_id] = tx.case_ids()
            [sealed] = [row for row in tx.evidence(case_id) if row.evidence_id == ref]
        for role, role_rows in wire_rows.items():
            assert role_rows
            confirmed = {item["content_sha256"] for who, item in receipts if who == role}
            assert role_rows.keys() <= confirmed
            for row in role_rows.values():
                assert row["fact"] == sealed.fact
                assert row["observation_id"] == sealed.observation_id
                assert row["version"]["state_epoch"] == sealed.version.state_epoch
                assert row["version"]["config_epoch"] == sealed.version.config_epoch
    else:
        assert result.diagnostic_decision == "abstain" and "EVIDENCE_NOT_DELIVERED" in issues, (
            steps,
            issues,
        )
