"""Fixed decisions exercise SCP using the same synthetic captures as C1-H."""
import json
import os
from hashlib import sha256
from pathlib import Path

from native_tool_fixture import stored_material
import pytest
from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.report_admission import committed_report, report_delivery_record_matches
from test_causal_reasoning_c1_h_offline import LOCAL, make_fixture, run_offline
from test_causal_reasoning_e0_worlds import GAP, MATERIAL, RIB, TABLE
from test_p3_s5_verification import events, sdk_role, working_windows
from test_p3_s5_verification import s5 as s5


@pytest.mark.parametrize(("case", "slot"), [("04", 0), ("05", 1), ("06", 2), ("09", 0)])
async def test_scp_preserves_historical_capture_through_real_host(s5, tmp_path, case, slot):
    destination = os.getenv("SCP_WIRE_EXPORT")
    directory = (Path(destination) if destination else tmp_path) / f"case-{case}"
    seen = {}
    errors = []
    test_statement = ("The scoped capture has no matched packet observation." if slot == 2
                      else "The matched edge packet used the pool address and was forwarded.")

    def ref(command):
        return seen[command]["evidence_ref"]

    def look(command, operation, query=None):
        return ("look", {"request": {
            "operation": operation, "observation_ids": [seen[command]["ref"]],
            **({"query": query} if query else {"stream": "stdout"}),
        }})

    def exercise(turn, payload, tools):
        if turn == 1:
            for command in (RIB, MATERIAL):
                [seen[command]] = working_windows(payload, command)
            assert seen[RIB]["text"] == TABLE
            return [("learn", {
                "skill_id": skill, "purpose": "Check routing semantics in the scoped assessment.",
            }) for skill in ("diagnostic.l3_reachability", "diagnostic.routing")]
        if case == "05":
            if turn == 2:
                return [look(MATERIAL, "search", "198.51.100.42"), look(RIB, "search", "0.0.0.0/0")]
            if turn == 3:
                return [look(RIB, "search", "10.1.110"), look(MATERIAL, "search", "DROPPED_NO_MATCHING_ROUTE")]
            assert turn == 4 and "observe" in tools and payload["execution_phase"] == "INVESTIGATION"
            return [("report", {
                "status": "SUPPORTED", "rationale": "The matched packet was dropped at the assigned lookup.",
                "basis_refs": [ref(RIB), ref(MATERIAL)],
            })]
        claim_turn = 2 if case == "09" else 3
        if turn < claim_turn:
            return [look(RIB, "search", "0.0.0.0/0"), look(MATERIAL, "search", "198.51.100.42")]
        if turn == claim_turn:
            return [("claim", {"claims": [
                {"statement": LOCAL, "status": "SUPPORTED", "rationale": "The captured public RIB is scoped.",
                 "basis_refs": [ref(RIB)]},
                {"statement": test_statement, "status": "SUPPORTED", "rationale": "Scope to this capture.",
                 "basis_refs": [ref(MATERIAL)]},
            ]})]
        if turn == claim_turn + 1 and slot == 0:
            return [look(RIB, "restore"), look(MATERIAL, "restore")]
        if case == "04":
            assert turn == 5 and {"observe", "report"} <= tools
            return [("report", {"status": "REFUTED", "rationale": test_statement,
                                "basis_refs": [ref(RIB), ref(MATERIAL)]})]
        if turn == (4 if case in {"06", "09"} else 5):
            nodes = payload["context"]["cognition_graph"]["nodes"]
            [hyp] = [node for node in nodes if node["kind"] == "hypothesis"]
            [claim] = [node for node in nodes if node.get("statement") == test_statement]
            return [("relate", {"relations": [{
                "source_ref": claim["version_ref"], "target_ref": hyp["version_ref"], "relation": "REFUTES",
                "reason": test_statement,
            }]})]
        assert turn == 5
        return [("report", {
            "status": "PROVISIONAL" if slot == 2 else "REFUTED",
            "rationale": test_statement,
            "basis_refs": [ref(RIB), ref(MATERIAL)], "unresolved": [GAP] if slot == 2 else [],
        })]

    def actions(*args):
        try:
            return exercise(*args)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store, horizon = await run_offline(s5, make_fixture(s5, slot), directory, actions)
    if errors:
        raise errors[0]
    wires = list(sdk_role(directory, "# Hypothesis Verification Agent"))
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        [pointer] = [row["payload"] for row in journal
                     if row["kind"] == "verification_report" and row["payload"].get("report_ref")]
        assert "rationale" not in pointer and "basis_refs" not in pointer
        persisted = committed_report(tx, result.case_id, pointer)
        [confirmation] = [row["payload"] for row in journal if row["kind"] == "verification_report_delivered"]
        assert report_delivery_record_matches(persisted, confirmation)
    summaries = []
    sizes = [
        x["body_bytes"] for f in sorted((directory / "sdk").glob("*-request.json"))
        if (x := json.loads(f.read_bytes())).get("components", {}).get("role") == "hva"
    ]
    expected_bytes = {"04": 621, "05": 636, "06": 408, "09": 621}[case]
    for (wire, payload), size in zip(wires, sizes, strict=True):
        rows = material_ranges(payload)
        assert sum(len(w["text"].encode()) for w in rows) == expected_bytes
        assert {w["command"]: w["source_ref"].removeprefix("receipt:") for w in rows} == {
            key: val["source_ref"].removeprefix("receipt:") for key, val in seen.items()
        }
        for w in rows:
            assert "slice_digest" not in w
            assert any(entry["kind"] == "evidence_window_delivered"
                       and "receipt:" + entry["payload"]["receipt_id"] == stored_material(store, result.case_id)[w["source_ref"]]
                       and entry["payload"]["slice_digest"] == sha256(w["text"].encode()).hexdigest()
                       for entry in journal)
        for message in wire["messages"][1:-1]:
            if message["role"] == "tool":
                assert not any(w["text"] in message["content"] for w in rows)
        summaries.append({
            "phase": payload["execution_phase"], "raw_bytes": expected_bytes, "request_bytes": size,
            "tool_menu": [x["function"]["name"] for x in wire["tools"]],
        })
    if case in {"04", "09"}:
        restores = [p for p in events(result, "evidence_access")
                    if p.get("operation") == "restore" and p.get("status") == "ALREADY_IN_CONTEXT"]
        assert len(restores) == 2
    report = persisted.model_dump(mode="json", exclude_defaults=True)
    assert report["conclusion"] == ("SUPPORTED" if case == "05" else "PROVISIONAL" if case == "06" else "REFUTED")
    assert set(report["basis_refs"]) == {stored_material(store, result.case_id)[ref(cmd)] for cmd in (RIB, MATERIAL)}
    [delivery] = events(result, "verification_report_delivered")
    assert delivery["report_ref"] == report["report_ref"]
    if case == "05":
        assert not wires[-1][1].get("closing_reason")
        [capture] = working_windows(wires[-1][1], MATERIAL)
        assert json.loads(capture["text"])["observed_packet"]["forwarding_result"] == "DROPPED_NO_MATCHING_ROUTE"
    if case == "06":
        assert any(row["relation"] == "REFUTES" for row in
                   wires[-1][1]["context"]["cognition_graph"]["relations"])
    [assignment] = events(result, "verification_assignment")
    deliveries = [e for e in events(result, "evidence_window_delivered")
                  if e["actor"] == assignment["assignment_ref"]]
    assert {e["receipt_id"] for e in deliveries} == {stored_material(store, result.case_id)[item["source_ref"]].removeprefix("receipt:") for item in seen.values()}
    (directory / "witness.json").write_text(json.dumps(summaries, indent=2))


async def test_scp_full_sdk_capacity_can_exclude_raw_that_fits_raw_budget(s5, tmp_path, monkeypatch):
    from pydantic_core import to_json

    from anthill.infrastructure.agent_backends import structured_openai

    def report(turn, payload, tools):
        refs = [w["evidence_ref"] for w in material_ranges(payload) if w.get("evidence_ref")]
        return [("report", {"status": "PROVISIONAL" if refs else "UNDETERMINED",
                            "rationale": "The sampled flow remains unresolved.",
                            "basis_refs": refs, "unresolved": [GAP]})]

    fixture = make_fixture(s5, 2)
    first = tmp_path / "unlimited"
    await run_offline(s5, fixture, first, report)
    full, payload = next(sdk_role(first, "# Hypothesis Verification Agent"))
    assert len(material_ranges(payload)) == 2

    def counted(wire, current):
        messages = [{**m} for m in wire["messages"][1:]]
        messages[-1]["content"] = to_json(current).decode()
        return counted_serialized(wire, messages)

    def counted_serialized(wire, messages):
        return (len(wire["messages"][0]["content"].encode()) + len(to_json(messages))
                + len(json.dumps(wire["tools"], separators=(",", ":")).encode()))

    from copy import deepcopy
    fixed = deepcopy(payload)
    for item in fixed["context"]["materials"]:
        item.pop("ranges", None)
    limit = counted(full, fixed) + 500
    assert limit < counted_serialized(full, full["messages"][1:])
    original = structured_openai.OpenAIStructuredModel._propose_once

    async def cap(self, role, *args, **kwargs):
        if role == "diagnosis.verifier":
            with monkeypatch.context() as env:
                env.setattr(structured_openai, "MAX_INPUT_BYTES", limit)
                return await original(self, role, *args, **kwargs)
        return await original(self, role, *args, **kwargs)

    monkeypatch.setattr(structured_openai.OpenAIStructuredModel, "_propose_once", cap)
    constrained = tmp_path / "constrained"
    result, _, _ = await run_offline(s5, fixture, constrained, report)
    actual, current = next(sdk_role(constrained, "# Hypothesis Verification Agent"))
    assert counted_serialized(actual, actual["messages"][1:]) <= limit
    assert actual["tools"] == full["tools"] and current["goal"]["proposition"] == payload["goal"]["proposition"]
    drops = [w for dispatch in events(result, "evidence_working_set_dispatched")
             for w in dispatch["omitted_windows"] if w["code"] == "MODEL_INPUT_CAPACITY"]
    assert drops and all(x["reason"] == "CAPACITY_PRESSURE" and x["priority_keys"] for x in drops)
    assert sum(len(x["text"].encode()) for x in material_ranges(current)) < 408


async def test_scp_claim_can_raise_complete_request_cost_without_becoming_an_eviction_reason(s5, tmp_path, monkeypatch):
    from pydantic_core import to_json

    from anthill.infrastructure.agent_backends import structured_openai

    def acts(turn, payload, tools):
        if turn == 1:
            [source] = working_windows(payload, RIB)
            return [("claim", {"claims": [{
                "statement": LOCAL, "status": "SUPPORTED", "basis_refs": [source["evidence_ref"]],
                "rationale": "The current public table is scoped to the reported edge.",
            }]})]
        [claim] = [n for n in payload["context"]["cognition_graph"]["nodes"] if n["kind"] == "claim"]
        assert claim["statement"] == LOCAL
        return [("report", {"status": "PROVISIONAL", "basis_refs": [claim["version_ref"]],
                            "rationale": "The lookup destination is still unknown.", "unresolved": [GAP]})]

    fixture = make_fixture(s5, 2)
    unrestricted = tmp_path / "claim-no-pressure"
    baseline, _, _ = await run_offline(s5, fixture, unrestricted, acts)
    assert any(p.get("report_ref") for p in events(baseline, "verification_report"))
    before, after = list(sdk_role(unrestricted, "# Hypothesis Verification Agent"))[:2]
    wire, payload = after
    def size(body, current):
        messages = [{**m} for m in body["messages"][1:]]
        messages[-1]["content"] = to_json(current).decode()
        return (len(body["messages"][0]["content"].encode()) + len(to_json(messages))
                + len(json.dumps(body["tools"], separators=(",", ":")).encode()))

    from copy import deepcopy
    fixed = deepcopy(payload)
    for item in fixed["context"]["materials"]:
        item.pop("ranges", None)
    limit = max(size(wire, fixed) + 500, size(*before))
    assert limit < size(wire, payload)
    original = structured_openai.OpenAIStructuredModel._propose_once
    calls = 0
    async def cut(self, role, *args, **kwargs):
        nonlocal calls
        if role == "diagnosis.verifier":
            calls += 1
            if calls == 2:
                with monkeypatch.context() as env:
                    env.setattr(structured_openai, "MAX_INPUT_BYTES", limit)
                    return await original(self, role, *args, **kwargs)
        return await original(self, role, *args, **kwargs)

    monkeypatch.setattr(structured_openai.OpenAIStructuredModel, "_propose_once", cut)
    result, store, _ = await run_offline(s5, make_fixture(s5, 2), tmp_path / "claim-pressure", acts)
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        [pointer] = [row["payload"] for row in journal
                     if row["kind"] == "verification_report" and row["payload"].get("report_ref")]
        persisted = committed_report(tx, result.case_id, pointer)
        [confirmation] = [row["payload"] for row in journal
                          if row["kind"] == "verification_report_delivered"]
        assert report_delivery_record_matches(persisted, confirmation)
    assert persisted.conclusion == "PROVISIONAL"
    assert persisted.basis_refs[0].startswith("claim:")
    omitted = [w for e in events(result, "evidence_working_set_dispatched") for w in e["omitted_windows"]]
    assert any(w["code"] == "MODEL_INPUT_CAPACITY" and w["reason"] == "CAPACITY_PRESSURE" for w in omitted)
    assert all(w.get("reason") != "CLAIM_COMMITTED" for w in omitted)


async def test_report_restores_context_beyond_cited_tail_to_gda(s5, tmp_path, monkeypatch):
    from anthill.case.evidence_access import EvidenceAccess

    fixture = make_fixture(s5, 0)
    key = next(key for key in fixture.replies if key[1] == MATERIAL)
    reply = json.loads(fixture.replies[key])
    reply["result"] = "x" * 4096 + "visible middle\n" + "y" * 4081 + reply["result"]
    fixture.replies[key] = json.dumps(reply).encode()
    prepare = EvidenceAccess.prepare_handoff

    reported = False

    def tail_only(self, observation_id, end, **kwargs):
        # Reproduce an earlier incomplete Scoping handoff. Exact requests
        # from verification still go through normal receiver authorization.
        if self.actor.startswith("diagnosis.general:") and not reported:
            size = self.archived_stdout_hint(observation_id)["captured_bytes"]
            if size > 8192:
                if end is not None and end <= 8192:
                    return None
                kwargs["start"] = 8192
                end = size
        return prepare(self, observation_id, end, **kwargs)

    monkeypatch.setattr(EvidenceAccess, "prepare_handoff", tail_only)
    directory = tmp_path / "source-context"

    def report(turn, payload, tools):
        windows = working_windows(payload, MATERIAL)
        if len(windows) < 3 and turn == 1:
            [source] = [m for m in payload["context"]["materials"] if m["command"] == MATERIAL]
            return [("look", {"request": {"operation": "restore", "stream": "stdout",
                                           "observation_ids": [source["ref"]]}})]
        [_, middle, tail] = windows
        nonlocal reported
        reported = True
        assert "visible middle" in middle["text"]
        return [("report", {"status": "PROVISIONAL", "rationale": "Limited to this capture.",
                            "basis_refs": [tail["evidence_ref"]], "unresolved": [GAP]})]

    result, store, _ = await run_offline(s5, fixture, directory, report)
    wires = [working_windows(payload, MATERIAL)
             for _, payload in sdk_role(directory, "# General Diagnosis Agent")]
    assert [[w["start_byte"] for w in batch] for batch in wires] == [[8192], [8192], [0, 4096, 8192]]
    with store.transaction(write=False) as tx:
        [pointer] = [row["payload"] for row in tx.diagnosis_events(result.case_id)
                     if row["kind"] == "verification_report"]
        persisted = committed_report(tx, result.case_id, pointer)
    index = stored_material(store, result.case_id)
    assert persisted.basis_refs == (index[wires[-1][-1]["evidence_ref"]],)
    assert any(p["actor"].startswith("diagnosis.general:") and p["substantive"]
               and p["evidence_ref"] == index[wires[-1][1]["evidence_ref"]]
               for p in events(result, "evidence_window_delivered"))
