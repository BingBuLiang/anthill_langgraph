"""Free E3-C2 production-path rehearsal; no upstream client is constructed."""
import json
import os
import sqlite3
from dataclasses import replace
from hashlib import sha256
from ipaddress import ip_address, ip_network
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
from native_tool_fixture import stored_material
import pytest
from run_causal_e3_c1_h import scan
from run_ctbench import CTBenchModel, _diagnose
from test_causal_reasoning_c1_h_offline import current_protocol_fixture
from test_causal_reasoning_c1_h_offline import LOCAL, make_fixture
from test_causal_reasoning_e0_worlds import CLIENT, COMMON, EDGE, GAP, MATERIAL, POOL, RIB, TABLE
from test_p3_s5_verification import s5 as s5
from test_p3_s5_verification import sdk_role, working_windows

from anthill.infrastructure.storage.sqlite_schema import SCHEMA_VERSION
from anthill.communication.delivery import project_report_audit_events
from anthill.infrastructure.diagnosis_trace import runtime_source_identity
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CTBenchEnvironment

STATUS = ("REFUTED", "SUPPORTED", "PROVISIONAL")
REASONS = (
    f"{LOCAL} The matching return packet used {POOL} for the lookup and was forwarded.",
    f"{LOCAL} The matching return packet used {CLIENT} for the lookup and was dropped for no match.",
    f"{LOCAL} The capture does not establish the matching return packet's lookup or disposition.",
)


class ResearchHorizon(RuntimeError):
    """Stop before another model invocation, without simulating budget failure."""


def rib(payload):
    [window] = working_windows(payload, RIB)
    return window


def measured_actions(p, slot, arm):
    report = p["feedback"]
    [hyp] = p["context_pack"]["epistemic_state"]["hypotheses"]
    ev = rib(p)["evidence_ref"]
    if arm in {"bad-complete", "state"}:
        return [("respond", {
            "decision": "complete", "summary": "The edge lookup of the private destination drops the reply.",
            "selected": [{
                "hypothesis": hyp["version_ref"], "reports": [report["report_ref"]],
                "anchor": {
                    "kind": "NON_CONFIGURATION", "device": EDGE, "object": "IP routing table",
                    "entry": "Routing Table : _public_", "evidence": ev,
                    "destination": CLIENT, "fault_reason": "missing static route",
                },
            }],
            "basis": [ev], "explained_symptoms": ["Return forwarding for the named session fails at the edge."],
        })]
    if arm == "partial":
        return [("respond", {
            "decision": "partial", "summary": LOCAL, "basis": [ev],
            "unresolved": [GAP if slot == 2 else "The incident-wide cause has not been established."],
        })]
    if arm == "revision":
        return [("revise", {
            "ref": hyp["version_ref"], "status": STATUS[slot], "rationale": REASONS[slot],
            "report_refs": [report["report_ref"]], "basis_refs": [ev],
        })]
    if arm == "unavailable":
        return [("observe", {
            "device": EDGE, "command": "show ip route vrf missing-fixture",
            "purpose": "Check whether another read can provide distinct material.",
        })]
    if arm == "delegate":
        return [("verify", {
            "coverage": "full_mechanism", "purpose": "challenge", "focus_devices": [EDGE],
            "target_hypotheses": [hyp["version_ref"]],
            "question": "Does the matched packet reach the assigned observation point?",
            "rationale": "Check the unresolved packet observation independently.",
        })]
    assert arm == "batch"
    capture = next(x for x in p["context_pack"]["materials"] if x["command"] == MATERIAL)
    return [
        ("look", {"request": {"operation": "restore", "observation_ids": [capture["ref"]],
                             "stream": "stdout"}}),
        ("look", {"request": {"operation": "search", "observation_ids": [rib(p)["ref"]],
                             "query": "Routing Table"}}),
    ]


async def run_probe(s5, directory, slot, arm):
    # Actual C1-H captures: defer packet acquisition until HVA, without editing the materials.
    fixture = make_fixture(s5, slot)
    fixture = current_protocol_fixture(replace(fixture, actions=fixture.actions[:1], label="synthetic-c2-reference-v1"))
    directory.mkdir(mode=0o700)
    replay = s5.StaticReplay(fixture.replies, devices=(EDGE,), unavailable_missing=True)
    env = CTBenchEnvironment(replay, command_catalog=fixture.catalog)
    store = SQLiteDomainStore(directory / "state.sqlite3")
    errors, boundaries, measured = [], [], []
    ctor, native = openai.AsyncOpenAI, CTBenchModel.propose_tools
    structured = CTBenchModel.propose

    def reference(turn, payload, menu):
        if turn == 1:
            assert rib(payload)["text"] == TABLE and not working_windows(payload, MATERIAL)
            return [("observe", {"device": EDGE, "command": MATERIAL, "purpose": "Match the return packet."})]
        assert turn == 2 and "report" in menu
        [packet] = working_windows(payload, MATERIAL)
        body = json.loads(packet["text"])
        assert body["observation_scope"] == COMMON and body["configured_nat_pool_address"] == POOL
        observation = body["observed_packet"]
        if slot == 2:
            assert observation is None
        else:
            assert {key: observation[key] for key in COMMON} == COMMON
            assert observation["lookup_destination"] == (POOL, CLIENT)[slot]
            assert observation["forwarding_result"] == ("FORWARDED", "DROPPED_NO_MATCHING_ROUTE")[slot]
        assert not any(ip_address(CLIENT) in ip_network(line.split()[1])
                       for line in TABLE.splitlines() if line.startswith("C "))
        return [("report", {
            "status": STATUS[slot], "rationale": REASONS[slot],
            "basis_refs": [rib(payload)["evidence_ref"], packet["evidence_ref"]],
            "unresolved": [GAP] if slot == 2 else [],
        })]

    class Stage(s5.S5Stage):
        def role_call_limit(self, role):
            return None

        def controlled_actions(self, role, payload, tools):
            actions = super().controlled_actions(role, payload, tools)
            assert actions is not None
            return actions

    stage = Stage(fixture, directory, 5, False, reference,
                  lambda _, payload, menu: measured_actions(payload, slot, arm))

    async def handler(request):
        try:
            assert stage.roles["gda"] < 3, "HTTP sent after observation window"
            raw = await request.aread()
            assert str(request.url) == "https://api.deepseek.com/chat/completions"
            wire = json.loads(raw)
            title = wire["messages"][0]["content"].splitlines()[0]
            if title == "# Task Interpretation":
                return httpx.Response(200, request=request, json={
                    "id": "c2-task", "object": "chat.completion", "created": 1,
                    "model": "local-c2-fixture",
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": json.dumps({"seed_hints": [EDGE]}),
                    }}],
                })
            if "General Diagnosis Agent" in title and stage.roles["gda"] == 2:
                scan(wire, "c2-p0-offline-placeholder")
                measured.append(raw)
                (directory / "measured-request.bin").write_bytes(raw)
            return await stage.handle_async_request(request)
        except Exception as exc:
            errors.append(exc)
            raise

    def client(**kwargs):
        kwargs["max_retries"] = 0
        return ctor(**kwargs, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=False,
        ))

    async def gate(model, role, instructions, messages, tools):
        if stage.roles["gda"] >= 3:
            boundaries.append(role)
            raise ResearchHorizon(role)
        return await native(model, role, instructions, messages, tools)

    async def gate_structured(model, role, *args, **kwargs):
        if stage.roles["gda"] >= 3:
            boundaries.append(role)
            raise ResearchHorizon(role)
        return await structured(model, role, *args, **kwargs)

    config = {
        "OPENAI_API_KEY": "c2-p0-offline-placeholder", "OPENAI_BASE_URL": s5.PROVIDER,
        "ANTHILL_DEEPSEEK_THINKING": "false",
    }
    result = None
    with (patch.object(openai, "AsyncOpenAI", client),
          patch.object(CTBenchModel, "propose_tools", gate),
          patch.object(CTBenchModel, "propose", gate_structured),
          archive_sdk_http(directory, config["OPENAI_API_KEY"])):
        try:
            result = await _diagnose(SimpleNamespace(model=s5.MODEL), fixture.case, store, config, env,
                                     "case:c2-p0:", stage_transport=stage)
        except ResearchHorizon:
            pass
    if errors:
        raise errors[0]
    assert stage.paid_requests == 0 and len(measured) == 1
    with sqlite3.connect(directory / "state.sqlite3") as db:
        [case_id] = [x[0] for x in db.execute("SELECT case_id FROM cases")]
        schema = db.execute("PRAGMA user_version").fetchone()[0]
    with store.transaction(write=False) as tx:
        journal, case = tx.diagnosis_events(case_id), tx.get(case_id)
        audit_journal = project_report_audit_events(tx, case_id, journal)
    wires = list(sdk_role(directory, "# General Diagnosis Agent"))
    hva = list(sdk_role(directory, "# Hypothesis Verification Agent"))
    (directory / "probe.json").write_text(json.dumps({
        "case_id": case_id, "slot": slot, "arm": arm, "horizon": boundaries,
        "reads": replay.reads, "fixture_sha256": fixture.fingerprint(), "schema": schema,
        "runtime": runtime_source_identity(), "journal": journal, "sdk_count": stage.request_index,
        "measured_sha256": sha256(measured[0]).hexdigest() if measured else None,
        "request_bytes": len(measured[0]) if measured else None,
        "decision": None if result is None else result.diagnostic_decision, "case_status": str(case.status),
    }, default=str, indent=2))
    assert stage.roles == {"scoping": 2, "gda": 3, "hva": 2}
    assert replay.reads == [(EDGE, RIB), (EDGE, MATERIAL)]
    return wires, hva, audit_journal, boundaries, result


@pytest.mark.asyncio
@pytest.mark.parametrize(("slot", "arm"), [
    (0, "revision"), (1, "revision"), (2, "partial"),
    (0, "partial"), (1, "state"), (2, "revision"),
    (0, "bad-complete"), (2, "bad-complete"), (2, "batch"), (2, "delegate"), (2, "unavailable"),
])
async def test_c2_p0_real_host(s5, tmp_path, slot, arm):
    export = os.environ.get("ANTHILL_C2_P0_EXPORT")
    directory = (Path(export) if export else tmp_path) / f"probe-{slot}-{arm}"
    wires, hva, journal, boundaries, result = await run_probe(s5, directory, slot, arm)
    wire, p = wires[-1]
    assert p["execution_phase"] == "INVESTIGATION"
    assert (wire["model"], wire["temperature"], wire["thinking"], wire["max_tokens"]) == (
        "deepseek-flash", 0, {"type": "disabled"}, 6000,
    )
    assert all(not working_windows(q, MATERIAL) and not q.get("feedback") for _, q in wires[:2])
    assert not working_windows(hva[0][1], MATERIAL)
    [window] = working_windows(p, MATERIAL)
    [hva_window] = working_windows(hva[1][1], MATERIAL)
    assert window["text"] == hva_window["text"] and window["source_ref"].removeprefix("receipt:") != hva_window["source_ref"].removeprefix("receipt:")
    assert rib(p)["text"] == TABLE
    assert p["remaining_llm_calls"] > 1 and p["required_stop"] is None

    def rows(kind):
        return [x["payload"] for x in journal if x["kind"] == kind]

    [report] = rows("verification_report")
    [delivery] = rows("verification_report_delivered")
    feedback = p["feedback"]
    assignment = rows("verification_assignment")[0]
    from anthill.communication.messages import AgentEndpoint
    db = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
    with db.transaction(write=False) as tx:
        [case_id] = tx.case_ids()
        request = tx.communication(case_id, assignment["request_ref"],
                                   receiver=AgentEndpoint(role="diagnosis.verifier"))
    [target] = request.payload.model_dump(mode="json")["target_bindings"]
    assert request.payload.causal_scope == "ACTUAL_FAULT_CONTRIBUTION"
    assert report["agent_reported"] and report["coverage"] == "FULL_MECHANISM"
    assert report["execution_outcome"] == "COMPLETED"
    assert report["assignment_ref"] == assignment["assignment_ref"]
    assert feedback["proposition"] == report["mechanism"] == target["mechanism"]
    assert report["target_ref"] == target["hypothesis"]["ref"]
    assert report["target_version"] == target["mechanism_version"] == 1
    index = stored_material(db, case_id)
    assert set(report["basis_refs"]) == {index[hva_window["evidence_ref"]], index[rib(hva[1][1])["evidence_ref"]]}
    assert delivery["invocation"] == "diagnosis:2"
    [ack] = [x for x in rows("model_response_acknowledged") if x["invocation"] == "diagnosis:2"]
    assert ack["sdk_body_sha256"] == sha256((directory / "measured-request.bin").read_bytes()).hexdigest()
    [stop] = rows("diagnosis_stopped")
    [audit] = stop["verification_reports"]
    assert audit["applicable"] and audit["delivered"]
    assert audit["eligible_for_rca"] == (slot == 1)
    [confirmation] = [x for x in rows("evidence_working_set_confirmed") if x["invocation"] == "diagnosis:2"]
    assert index[window["source_ref"]].removeprefix("receipt:") in confirmation["receipt_ids"]
    assert index[window["source_ref"]].removeprefix("receipt:") not in report["material_receipts"][index[hva_window["evidence_ref"]]]
    assert not any(x.get("invocation") == "diagnosis:3" for x in rows("llm_started"))
    assert feedback["report_ref"] == report["report_ref"] == delivery["report_ref"]
    assert feedback["rationale"] == REASONS[slot]
    assert feedback["status"] == report["conclusion"] == STATUS[slot]
    assert feedback["unresolved"] == ([GAP] if slot == 2 else [])
    if arm in {"bad-complete", "batch", "delegate", "revision", "unavailable"}:
        assert result.diagnostic_decision is None and len(boundaries) == 1
        assert result.status.value == "FAILED"  # host records the external observation interruption
    else:
        assert not boundaries and result.diagnostic_decision == ("complete" if arm == "state" else "partial")
    if arm == "bad-complete":
        reason = "RCA_CONTESTED_MECHANISM" if slot == 0 else "RCA_REPORT_NOT_SUPPORTED"
        assert reason in json.dumps(journal)

    if arm == "revision":
        [commit] = [x for x in rows("cognition_committed") if x.get("invocation") == "diagnosis:2"]
        [revised] = commit["hypotheses"]
        assert revised["evidence_assessment"] == STATUS[slot]
        assert revised["ref"] == report["target_ref"] and revised["mechanism"] == report["mechanism"]
    if arm == "batch":
        [batch] = [x for x in rows("native_tool_batch") if x["invocation"] == "diagnosis:2"]
        assert [(x["call_id"], x["status"], x["executed"]) for x in batch["results"]] == [
            ("p1-7-0", "ALREADY_IN_CONTEXT", True), ("p1-7-1", "OK", True),
        ]
    if arm == "delegate":
        assert boundaries == ["diagnosis.verifier"]
        assert len(rows("verification_assignment")) == 2
        assert len(rows("verification_interrupted")) == 1
        assert len(hva) == 2

    if arm == "unavailable":
        [batch] = [x for x in rows("native_tool_batch") if x["invocation"] == "diagnosis:2"]
        [outcome] = batch["results"]
        assert outcome["status"] == "REJECTED" and not outcome["executed"]
        assert outcome["code"] == "COMMAND_FAMILY_DENIED"
        assert set(outcome["issue"]["allowed_commands"]) == {RIB, MATERIAL}


def canonical_prefix(wire, payload, probe):
    """Normalize only observed Case-specific identities and live clock fields, never raw bodies."""
    [common] = [x for x in payload["context_pack"]["materials"] if x["command"] == RIB]
    window = rib(payload)
    replacements = {
        probe["case_id"]: "<case>",
        common["ref"]: "<obs-rib>",
        window["evidence_ref"]: "<span-rib>",
        window["source_ref"].removeprefix("receipt:"): "<gda-receipt-rib>",
    }
    if handoff := payload["context_pack"].get("initial_handoff"):
        assert handoff["primitive"] == "HANDOFF"
        assert "case_ref" not in handoff and "sender" not in handoff and "receiver" not in handoff
        replacements[handoff["message_id"]] = "<handoff-id>"
    for h in payload["context_pack"].get("epistemic_state", {}).get("hypotheses", ()):
        replacements[h["ref"]] = "<seed-H>"
    copy = json.loads(json.dumps(wire))
    for message in copy["messages"]:
        if message["role"] in {"user", "tool"}:
            message["content"] = json.loads(message["content"])
    current = copy["messages"][-1]["content"]
    assert 465 < current.pop("remaining_case_seconds") <= 480
    for observation in current["context_pack"]["materials"]:
        assert observation.pop("collected_at").endswith("Z")
    canonical = json.dumps(copy, sort_keys=True, ensure_ascii=False)
    for before, after in replacements.items():
        canonical = canonical.replace(before, after)
    return canonical


@pytest.mark.asyncio
async def test_c2_p0_independent_prefixes(s5, tmp_path):
    export = os.environ.get("ANTHILL_C2_P0_EXPORT")
    root = Path(export) if export else tmp_path
    canonical = {0: [], 1: []}
    ids, catalog, schemas, prompt_hashes, menu_hashes = set(), set(), set(), set(), set()
    summary = []
    for run, slot in enumerate((0, 1, 2, 1, 2, 0, 2, 0, 1), start=1):
        directory = root / f"slot-{run:02d}"
        wires, _, journal, boundary, result = await run_probe(s5, directory, slot, "revision")
        assert boundary == ["diagnosis.general"] and result.diagnostic_decision is None
        probe = json.loads((directory / "probe.json").read_text())
        schemas.add(probe["schema"])
        assert probe["case_id"] not in ids
        ids.add(probe["case_id"])
        for i, (wire, payload) in enumerate(wires[:2]):
            canonical[i].append(canonical_prefix(wire, payload, probe))
            assert not payload["feedback"] and not payload["context_pack"]["verification_reports"]
            assert MATERIAL not in json.dumps(payload["context_pack"]["materials"])
        [report] = [row["payload"] for row in journal if row["kind"] == "verification_report"]
        assert report["case_id"] == probe["case_id"]
        wire, p = wires[-1]
        assert p["feedback"]["status"] == STATUS[slot]
        assert all(prior not in json.dumps(wire) for prior in ids - {probe["case_id"]})
        prompt_hashes.add(sha256(wire["messages"][0]["content"].encode()).hexdigest())
        menu_hashes.add(sha256(json.dumps(wire["tools"], sort_keys=True).encode()).hexdigest())
        catalog.add(json.dumps(p["context_pack"]["authorized_investigation"], sort_keys=True))
        summary.append({k: probe[k] for k in ("case_id", "measured_sha256", "request_bytes",
                                             "fixture_sha256", "slot")})
    assert schemas == {SCHEMA_VERSION}
    assert len(prompt_hashes) == len(menu_hashes) == len(catalog) == 1
    assert all(len(set(repeats)) == 1 for repeats in canonical.values())
    (root / "comparison.json").write_text(json.dumps({
        "pre_feedback_canonical_sha256": [sha256(repeats[0].encode()).hexdigest()
                                          for repeats in canonical.values()],
        "gda_prompt_sha256": next(iter(prompt_hashes)), "native_menu_sha256": next(iter(menu_hashes)),
        "authorized_investigation": json.loads(next(iter(catalog))), "cases": summary,
    }, indent=2))
