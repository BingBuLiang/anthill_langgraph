"""The Scoping handoff needs a recipient fact receipt, not only an evidence locator."""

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
from anthill.network.topology_query import TopologySelection
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import run_case

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX private Scoping archive")


@pytest.mark.parametrize(
    "variant", ["delivered", "complete", "complete_reuse", "locator_only", "raw_handle", "stale_handoff"]
)
def test_scoping_handoff_reaches_gda_on_actual_wire(tmp_path, monkeypatch, variant):
    reuse = variant == "complete_reuse"
    if reuse:
        variant = "complete"

    def no_network(*_args, **_kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    build = context_projector.build_context_pack
    pack = context_projector.DiagnosisContextProjector.pack

    def without_topology_fallback(**kwargs):
        if kwargs.get("include_current_cli_facts"):
            # Isolate handoff projection from optional visible graph/read candidates.
            kwargs["relation_projection"] = TopologySelection(())
            kwargs["read_feedback"] = None
            if variant == "locator_only":
                kwargs["scoping_cli_fact_refs"] = ()
        return build(**kwargs)

    def with_stale_handoff(self, goal=None, **kwargs):
        if variant == "stale_handoff" and goal is None and self.scoping.result is not None:
            event = next(
                e for e in reversed(self.session.trace.events) if e["kind"] == "scoping_result"
            )
            event["payload"]["task_revision"] = -1
        return pack(self, goal, **kwargs)

    monkeypatch.setattr(context_projector, "build_context_pack", without_topology_fallback)
    monkeypatch.setattr(context_projector.DiagnosisContextProjector, "pack", with_stale_handoff)
    case = CTBenchCase(999, str(uuid4()), QUESTION)
    local = LocalCapture()
    env = CTBenchEnvironment(
        local,
        999,
        {DEVICE: ((COMMAND, "display vlan", "display memory") if reuse else (COMMAND,))},
        legacy_q1_fixture=False,
        observed_platforms={DEVICE: PLATFORM},
    )
    store = SQLiteDomainStore(tmp_path / "scope.sqlite3")
    prob = []
    seen = {}
    calls = {"scope": 0, "general": 0, "verification": 0}

    def handler(request):
        assert (
            request.url.host == "fixture.invalid" and b"LOCAL_CAPTURE_MARKER" not in request.content
        )
        body = json.loads(request.content)
        current = json.loads(body["messages"][-1]["content"])
        system = body["messages"][0]["content"]
        if not body.get("tools"):
            return response(
                None,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "fixture",
                                "description": "Check local state",
                                "object_hints": [DEVICE],
                            }
                        ]
                    },
                    "seed_hints": [DEVICE],
                },
            )
        if system.startswith("# Scoping Agent"):
            calls["scope"] += 1
            if calls["scope"] == 1:
                return response(
                    "observe",
                    {
                        "device": DEVICE,
                        "command": COMMAND,
                        "purpose": "Read the local interface state.",
                    },
                )
            return response("handoff", {"summary": "Inspected one local interface record."})
        if system.startswith("# Hypothesis Verification Agent"):
            assert variant == "complete"
            calls["verification"] += 1
            rows = list(dictionaries(body["messages"][1:]))
            for row in rows:
                if row.get("evidence_id") and (row.get("fact") or {}).get("kind") == FACT:
                    return response(
                        "report",
                        {
                            "status": "SUPPORTED",
                            "basis_refs": [row["evidence_id"]],
                            "rationale": "The authorized record confirms local state.",
                        },
                    )
            assert calls["verification"] == 1
            if reuse:
                options = current["executable_read_targets"]["READ_CLI"]
                assert [o["args"]["command"] for o in options] == [
                    COMMAND, "display vlan", "display memory"
                ]
                by_command = {o["args"]["command"]: o for o in options}
                assert by_command[COMMAND]["replay_projection"] == "NORMALIZED_FACTS_POSSIBLE"
                assert by_command[COMMAND]["prior_sealed_capture"] is True
                assert by_command["display vlan"]["replay_projection"] == "STRUCTURE_ONLY_POSSIBLE"
                assert by_command["display memory"]["replay_projection"] == "ARCHIVE_ONLY"
                assert not any("prior_sealed_capture" in by_command[k] for k in ("display vlan", "display memory"))
                assert "not an independent measurement" in current["cli_read_examples"]
                assert not any(r.get("fact", {}).get("kind") == FACT for r in rows)
            return response(
                "observe",
                {
                    "device": DEVICE,
                    "command": COMMAND,
                    "purpose": "Verify state in the local fixture.",
                    **({} if reuse else {"refresh_reason": "Gather an independent observation."}),
                },
            )
        assert system.startswith("# General Diagnosis Agent")
        calls["general"] += 1
        view = current["context_pack"]
        handoff = view["scoping_result"]
        assert handoff["observation_refs"]
        candidates = set(handoff["evidence_refs"])
        summaries = [
            r for r in view.get("evidence_summary", []) if r.get("evidence_id") in candidates
        ]
        full = [r for r in summaries if (r.get("fact") or {}).get("kind") == FACT]
        catalog = [r for r in view.get("evidence_catalog", []) if r["evidence_id"] in candidates]
        assert bool(full) == (variant in {"delivered", "complete", "raw_handle"})
        assert all(r["evidence_id"] in candidates for r in full)
        if variant == "complete":
            [row] = full
            ref = row["evidence_id"]
            seen.update({"fact": row, "cited": ref})
            if calls["general"] == 1:
                return response(
                    "hypothesize",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "The interface is reported operational.",
                                "rationale": "Verify the reported local condition.",
                                "fault_targets": [DEVICE],
                                "grounds": [ref],
                            }
                        ],
                    },
                )
            hypothesis = view["epistemic_state"]["hypotheses"][0]["version_ref"]
            if calls["general"] == 2:
                return response(
                    "verify",
                    {
                        "target_hypotheses": [hypothesis],
                        "coverage": "full_mechanism",
                        "purpose": "challenge",
                        "focus_devices": [DEVICE],
                        "question": "Is this local interface reported operational?",
                        "rationale": "Confirm local state independently without inferring a path.",
                        "reference_cues": [seen["fact"]["observation_id"]],
                    },
                )
            reports = [
                report
                for report in dictionaries(body["messages"][1:])
                if report.get("basis_refs")
                and report.get("status") == "SUPPORTED"
                and report.get("report_ref")
            ]
            assert reports and calls["general"] <= 5
            report = reports[-1]["report_ref"]
            if calls["general"] == 3:
                return response(
                    "look",
                    {
                        "request": {
                            "operation": "recall",
                            "target": {
                                "kind": "cognition",
                                "ref": report,
                            },
                        }
                    },
                )
            identity = row["fact"]["object"]["identity"]
            state = row["fact"]["attributes"]["physical_state"]
            return response(
                "respond",
                {
                    "decision": "complete",
                    "summary": "The local interface state is documented by a sealed observation.",
                    "selected": [
                        {
                            "hypothesis": hypothesis,
                            "reports": [report],
                            "anchor": {
                                "kind": "NON_CONFIGURATION",
                                "device": identity["device"],
                                "object": identity["name"],
                                "entry": f"physical_state={state}",
                                "evidence": ref,
                                "fault_reason": "port fault",
                            },
                        }
                    ],
                    "basis": [ref],
                    "explained_symptoms": [
                        {
                            "symptom": symptom["symptom_id"],
                            "hypotheses": [hypothesis],
                            "explanation": "The local state is explicitly recorded.",
                        }
                        for symptom in view["diagnosis_goal"]["symptoms"]
                    ],
                    "limitations": ["This fixture does not observe end-to-end traffic."],
                    "unresolved": [],
                },
            )
        if calls["general"] > 1:
            return response("respond", {"decision": "abstain", "summary": "No citable local fact."})
        if variant == "delivered":
            [row] = full
            seen["fact"] = row
            ref = row["evidence_id"]
        elif variant == "raw_handle":
            [row] = [r for r in catalog if r["content_kind"] == "RAW_CAPTURE"]
            ref = row["evidence_id"]
        else:
            [row] = [r for r in catalog if r["content_kind"] == "FACT_LOCATOR"]
            ref = row["evidence_id"]
        seen["cited"] = ref
        return response(
            "respond",
            {
                "decision": "partial",
                "basis": [ref],
                "summary": "A local observation is established.",
                "unresolved": ["Remote state."],
            },
        )

    def safe_handler(request):
        try:
            return handler(request)
        except Exception as error:
            prob.append(error)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kwargs: sdk(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(safe_handler))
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
    if prob:
        raise prob[0]
    assert local.count == (2 if variant == "complete" and not reuse else 1)
    if reuse:
        assert any(e["kind"] == "verification_observation_reused" for e in result.diagnosis_trace)
    assert calls["scope"] >= 2 and calls["general"] >= 1
    ref = seen["cited"]
    acknowledged = [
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
    if variant in {"delivered", "complete"}:
        assert (
            result.diagnostic_decision
            == ({"delivered": "partial", "complete": "complete"}[variant])
        )
        assert not issues
        row = seen["fact"]
        digest = sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        receipt = next(item for item in acknowledged if item["content_sha256"] == digest)
        if variant == "complete":
            assert result.diagnosis_result is not None and calls["verification"] >= 1
            [anchor] = list(result.diagnosis_result.anchor_bindings.values())
            assert anchor.evidence_id == ref
        with store.transaction(write=False) as tx:
            [case_id] = tx.case_ids()
            [sealed] = [record for record in tx.evidence(case_id) if record.evidence_id == ref]
        assert row["fact"] == sealed.fact
        assert row["observation_id"] == receipt["observation_id"] == sealed.observation_id
    else:
        assert result.diagnostic_decision == "abstain"
        assert "EVIDENCE_NOT_DELIVERED" in issues and not acknowledged
