"""Actual SDK: the verifier may receive both committed facts, not just the last read."""

import asyncio
import json
import socket
import sys
from collections import Counter
from uuid import uuid4

import httpx
import openai
import pytest
from test_ctbench_indexed_evidence import COMMAND, DEVICE, QUESTION, dictionaries, response

from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.network import READ_CLI
from anthill.ctbench.case import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.diagnosis.agents.structured import ReadOnlyHistoryProof
from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.knowledge.skills import builtin_diagnostic_skills
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import output_spec, run_case

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX private observation archive")

PEER = "LAB-SECOND"
UNSUPPORTED = "display memory"
DEVICES = (DEVICE, PEER)


class Capture:
    def __init__(self):
        self.calls = Counter()

    async def request(self, route, params=None):
        if route.endswith("/health"):
            return HTTPReply(200, b'{"status":"ok"}')
        if route.endswith("/get_devices_list"):
            return HTTPReply(
                200,
                json.dumps(
                    {
                        "status": "success",
                        "question_id": 999,
                        "devices": DEVICES,
                        "device_count": 2,
                    }
                ).encode(),
            )
        device, command = params["device_name"], params["command"]
        assert device in DEVICES and command in (COMMAND, UNSUPPORTED)
        self.calls[device, command] += 1
        values = (
            "Interface IP Address/Mask Physical Protocol VPN\n"
            + "".join(f"GE1/0/{i} 192.0.2.{i}/24 up up --\n" for i in range(1, 12))
            if command == COMMAND
            else "An unparsed test record.\n"
        )
        return HTTPReply(
            200,
            json.dumps(
                {
                    "status": "success",
                    "device_name": device,
                    "command_executed": command,
                    "result": values + "LOCAL_CAPTURE_MARKER\n",
                }
            ).encode(),
        )


def batch(asks):
    envelope = response("observe", {}).json()
    envelope["choices"][0]["message"]["tool_calls"] = [
        response(
            "observe",
            {
                "device": device,
                "command": command,
                "purpose": "Read the local fixture.",
            },
        ).json()["choices"][0]["message"]["tool_calls"][0]
        for device, command in asks
    ]
    return httpx.Response(200, json=envelope)


@pytest.mark.parametrize(
    ("reverse", "allow_raw", "forge_raw"),
    [(False, False, False), (True, False, True), (False, True, False)],
    ids=["unsupported-last", "unsupported-first-check-raw-denial", "raw-enabled"],
)
def test_hva_projects_all_observed_current_facts(
    tmp_path, monkeypatch, reverse, allow_raw, forge_raw
):
    def deny(*_args, **_kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    local = Capture()
    env = CTBenchEnvironment(
        local,
        999,
        dict.fromkeys(DEVICES, (COMMAND, UNSUPPORTED)),
        legacy_q1_fixture=False,
        observed_platforms=dict.fromkeys(DEVICES, PLATFORM),
    )
    turns = Counter()
    groups = []
    original_group = ModelVerificationPlanner._history_proof

    def record_group(self, dependencies, *, raw_text_available):
        proof = original_group(self, dependencies, raw_text_available=raw_text_available)
        if dependencies:
            groups.append(isinstance(proof, ReadOnlyHistoryProof))
        return proof

    monkeypatch.setattr(ModelVerificationPlanner, "_history_proof", record_group)
    errors = []
    seen = {}
    store = SQLiteDomainStore(tmp_path / "fixture.sqlite3")

    def handle(request):
        assert request.url.host == "fixture.invalid"
        if not allow_raw:
            assert b"LOCAL_CAPTURE_MARKER" not in request.content
        wire = json.loads(request.content)
        current = json.loads(wire["messages"][-1]["content"])
        system = wire["messages"][0]["content"]
        if not wire.get("tools"):
            return response(
                None,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "fixture",
                                "description": "Compare local reported state.",
                                "object_hints": list(DEVICES),
                            }
                        ]
                    },
                    "seed_hints": list(DEVICES),
                },
            )
        if system.startswith("# Scoping Agent"):
            turns["scope"] += 1
            if turns["scope"] <= len(DEVICES):
                return batch([(DEVICES[turns["scope"] - 1], COMMAND)])
            return response("handoff", {"summary": "Recorded local observations at two targets."})
        if system.startswith("# Hypothesis Verification Agent"):
            turns["hva"] += 1
            context = current["context"]
            if "basis" not in seen and not seen.get("issued_batch"):
                menu = {tool["function"]["name"]: tool["function"] for tool in wire["tools"]}
                assert {"explore", "observe", "report"} <= menu.keys()
                assert ("look" in menu) == allow_raw
                if allow_raw:
                    variants = menu["look"]["parameters"]["$defs"]["EvidenceAction"]
                    assert set(variants["discriminator"]["mapping"]) == {"search", "restore"}
                if forge_raw and turns["hva"] == 1:
                    [obs, *_] = context["observation_summary"]
                    return response(
                        "look",
                        {
                            "request": {
                                "operation": "restore",
                                "observation_ids": [obs["observation_id"]],
                            }
                        },
                    )
                seen["issued_batch"] = True
                ready = current["executable_read_targets"]["READ_CLI"]
                assert {row["device"] for row in ready if row.get("prior_sealed_capture")} == set(
                    DEVICES
                )
                items = [(device, COMMAND) for device in DEVICES] + [(DEVICE, UNSUPPORTED)]
                return batch(items[::-1] if reverse else items)
            facts = [
                row
                for row in context["evidence_summary"]
                if (row.get("fact") or {}).get("kind") == FACT
            ]
            by_device = {
                d: [row for row in facts if row["fact"]["object"]["identity"]["device"] == d]
                for d in DEVICES
            }
            assert all(len(rows) == 11 for rows in by_device.values()), {
                d: len(rows) for d, rows in by_device.items()
            }
            assert all(row["fact"].get("attributes") for row in facts)
            basis = [rows[0]["evidence_id"] for rows in by_device.values()]
            seen["basis"] = basis
            return response(
                "report",
                {
                    "status": "SUPPORTED",
                    "basis_refs": basis,
                    "rationale": "Both authorized local state records were read and agree.",
                },
            )
        assert system.startswith("# General Diagnosis Agent")
        turns["general"] += 1
        context = current["context_pack"]
        if turns["general"] == 1:
            return response(
                "hypothesize",
                {
                    "hypotheses": [
                        {
                            "mechanism": "Both local link states can be compared.",
                            "rationale": "Test the recorded condition.",
                            "fault_targets": list(DEVICES),
                        }
                    ]
                },
            )
        if turns["general"] == 2:
            hyp = context["epistemic_state"]["hypotheses"][0]["version_ref"]
            return response(
                "verify",
                {
                    "target_hypotheses": [hyp],
                    "coverage": "full_mechanism",
                    "focus_devices": list(DEVICES),
                    "question": "Do the local states agree?",
                    "rationale": "Compare the two authorized local observations.",
                },
            )
        reports = [
            row
            for row in dictionaries(wire["messages"][1:])
            if row.get("status") == "SUPPORTED" and row.get("report_ref")
        ]
        if reports:
            return response(
                "respond",
                {
                    "decision": "partial",
                    "reports": [reports[-1]["report_ref"]],
                    "summary": "The local observations are consistent; wider behavior is unknown.",
                    "unresolved": ["Wider path behavior"],
                },
            )
        return response("respond", {"decision": "abstain", "summary": "No report received."})

    def safe_handle(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: sdk(
            **kw,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(safe_handle)),
        ),
    )

    def make_model(trace):
        return OpenAIStructuredModel(
            trace,
            api_key="fixture-only-key",
            base_url="https://fixture.invalid/v1",
            model="fixture",
            deepseek_thinking=False,
        )

    if allow_raw:
        app = VerificationCaseApplication(
            environment=env,
            capabilities=CapabilityRegistry(()),
            host_policy=HostPolicy(
                readable_devices=frozenset(DEVICES), allowed_operations=frozenset({READ_CLI})
            ),
            domain_store=store,
            allow_model_raw_output=True,
            model_factory=make_model,
            skill_registry=builtin_diagnostic_skills(),
        )
        result = asyncio.run(
            app.start(
                StartDiagnosisCommand(
                    case_id="case:" + uuid4().hex,
                    scenario_id=str(uuid4()),
                    question=QUESTION,
                    requested_read_devices=set(DEVICES),
                    output_spec=output_spec(QUESTION),
                )
            )
        )
    else:
        result = asyncio.run(
            run_case(CTBenchCase(999, str(uuid4()), QUESTION), env, store, make_model)
        )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "partial"
    assert groups and set(groups) == {not allow_raw}
    assert local.calls == {(DEVICE, COMMAND): 1, (PEER, COMMAND): 1, (DEVICE, UNSUPPORTED): 1}
    trace = result.diagnosis_trace
    if forge_raw:
        assert any(
            e["kind"] == "verification_model_failure"
            and e["payload"].get("code") == "TOOL_NOT_EXPOSED"
            for e in trace
        )
    assert sum(e["kind"] == "verification_observation_reused" for e in trace) == 2
    ack = {
        r["ref"]
        for e in trace
        if e["kind"] == "model_response_acknowledged"
        and e["payload"]["role"] == "diagnosis.verifier"
        for r in e["payload"]["reference_identities"]
        if r["layer"] == "normalized_evidence"
    }
    assert set(seen["basis"]) <= ack
    reports = [e["payload"] for e in trace if e["kind"] == "verification_report"]
    assert any(
        r.get("conclusion") == "SUPPORTED" and set(r["basis_refs"]) == set(seen["basis"])
        for r in reports
    )
