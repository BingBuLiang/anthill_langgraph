"""PoS/Wink remains advisory on the real Host and scripted SDK wire."""

import json
from collections import Counter
from re import sub

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive, proposal

from anthill.host import loop
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def _has_wink(ctx):
    return bool(ctx.get("pos_wink") or
                ctx.get("repetition_feedback", {}).get("investigation_guidance"))


@pytest.mark.parametrize(
    "mode", ["off", "shadow", "assist", "capacity", "retry", "priority", "refute"],
)
async def test_repeated_verifier_batch_and_valid_next_read(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "case.db")
    seen = Counter()
    contexts = []
    reports = []
    attempted_support = False
    if mode == "priority":
        infer = loop._infer

        async def priority_arrives(prepared, attempt, invoke):
            if "pos_wink" in prepared.context:
                prepared.wink_current = lambda: False
            return await infer(prepared, attempt, invoke)

        monkeypatch.setattr(loop, "_infer", priority_arrives)

    def count_input(messages, _tools):
        if mode == "capacity" and "investigation_guidance" in json.dumps(messages):
            return 8192
        if mode == "capacity" and '"pos_wink"' in json.dumps(messages):
            return 8192
        return 100

    def respond(ctx):
        nonlocal attempted_support
        role = ctx["capability"]
        seen[role] += 1
        step = seen[role]
        feedback = ctx["projection"]["feedback"]
        if role == GDA:
            assert not _has_wink(ctx)
            if step == 1:
                return [hypotheses(1)]
            if step == 2:
                return [request("H1", "Verify which path is blocked."), WAIT]
            if ctx["outbound"]:
                return [WAIT]
            reports.extend(e["message"] for e in ctx["events"]
                           if e.get("message", {}).get("verdict"))
            if mode == "refute" and reports and not attempted_support:
                attempted_support = True
                return [proposal("H1", [reports[-1]["message_id"]])]
            if any(r["name"] == "save_diagnosis" and r["outcome"] == "EXECUTED" for r in feedback):
                return [("finish_diagnosis", {"results": ["R1"]})]
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Path is unresolved."})]
        assert role == HVA
        contexts.append(ctx)
        rid = ctx["inbound"][0]
        if step == 1:
            return [read("ip addr")]
        if step in {2, 3}:
            return [window(1, 1)]
        if step == 4 and mode == "retry":
            assert _has_wink(ctx)
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
        read_step = 5 if mode == "retry" else 4
        if step == read_step:
            return [window(2, 2)]
        if mode == "refute":
            if step == 5:
                return [("record_evidence", {"observation_id": "O1", "line_ranges": [[2, 2]]})]
            if step == 6:
                return [("record_claims", {"claims": [{
                    "statement": "The second read confirms the link was open.",
                    "sources": ["E1"],
                    "refutes": [{"target": "H1@1", "reason": "The alleged blockage is absent."}],
                }]})]
            if step == 7:
                return [("report", {"request_id": rid, "references": ["C1"],
                                    "coverage": "PARTIAL", "verdict": "REFUTED",
                                    "reason": "The observed path was open."}), WAIT]
        return [inconclusive(rid, "A necessary condition remains unobserved."), WAIT]

    result, _, _ = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "archived data\nnew line\n"}},
        pos_wink=mode if mode in {"off", "shadow"} else "assist",
        provider_options={"provider_input_token_count": count_input},
    )
    assert result.status == "ABSTAINED"
    advised = [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)]
    assert advised == ([4] if mode in {"assist", "retry", "refute"} else [])
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
    reads = [e for e in events if e.get("name") == "read_observation" and e["kind"] == "action"]
    assert len(reads) == 3 and all(e["outcome"] == "EXECUTED" for e in reads)
    marks = [e["pos_wink"] for e in events if e.get("pos_wink", {}).get("candidate")]
    assert len(marks) == (0 if mode == "off" else 1)
    delivered = [e for e in events if e.get("pos_wink_delivered")]
    assert len(delivered) == (1 if mode in {"assist", "refute"} else 0)
    if mode == "shadow":
        assert marks[0]["suppressed"] == "SHADOW_ONLY"
    if mode == "capacity":
        assert marks[0]["suppressed"] == "INPUT_CAPACITY"
    if mode == "priority":
        assert any(e.get("pos_wink_suppression") == "PRIORITY_OR_AUTHORITY_CHANGED" for e in events)
    if mode == "retry":
        assert sum(e["kind"] == "retry" and e.get("reason_code") == "LLM_INPUT_LIMIT"
                   for e in events) == 1
    if mode == "refute":
        assert [r["verdict"] for r in reports] == ["REFUTED"]
        assert any(e.get("name") == "save_diagnosis" and e.get("outcome") == "REJECTED"
                   for e in events)


async def test_shadow_and_off_have_the_same_complete_provider_wires(tmp_path, monkeypatch):
    async def run(mode):
        store = SQLiteDomainStore(tmp_path / f"{mode}.db")
        seen = Counter()
        wires = []

        def respond(ctx):
            role = ctx["capability"]
            seen[role] += 1
            step = seen[role]
            if role == GDA:
                if step == 1:
                    return [hypotheses(1)]
                if step == 2:
                    return [request("H1", "Verify which path is blocked."), WAIT]
                if any(r["name"] == "save_diagnosis" for r in ctx["projection"]["feedback"]):
                    return [("finish_diagnosis", {"results": ["R1"]})]
                return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Path is unresolved."})]
            if step == 1:
                return [read("ip addr")]
            if step in (2, 3):
                return [window(1, 1)]
            if step == 4:
                return [window(2, 2)]
            return [inconclusive(ctx["inbound"][0], "A necessary condition remains open."), WAIT]

        with monkeypatch.context() as stub:
            result, _, reads = await run_captures(
                store, stub, respond, {"EXAMPLE": {"ip addr": "archived data\nnew line\n"}},
                pos_wink=mode, submitted=wires,
            )
        with store.transaction(write=False) as tx:
            events = tx.diagnosis_events(CASE)
            budget = tx.budget(CASE)[1]
            metered = {str(key): budget.remaining(key) for key in budget.limits}
        usage = [row["payload"].get("usage_tokens") for row in events
                 if row["kind"] == "provider_response"]
        assert sum(bool(e.get("pos_wink", {}).get("candidate")) for e in events) == (
            mode == "shadow"
        )
        assert not any(e.get("pos_wink_delivered") for e in events)

        ids = {}

        def stable_id(match):
            return ids.setdefault(match[0], f"<id-{len(ids) + 1}>")

        # Native invocation IDs and communication IDs are generated anew in each run.
        normalized = [
            json.loads(sub(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])|m:[A-Za-z0-9_-]{12}",
                           stable_id, json.dumps(wire, sort_keys=True)))
            for wire in wires
        ]
        decision = result.diagnosis_result.diagnostic_decision if result.diagnosis_result else None
        return normalized, metered, usage, reads, result.status, decision

    assert await run("off") == await run("shadow")

@pytest.mark.parametrize("case", ["stall", "existing_guidance", "changed_gap", "progress"])
async def test_hva_composite_stall_on_mock_sdk(tmp_path, monkeypatch, case):
    store = SQLiteDomainStore(tmp_path / "hva-stall.db")
    contexts = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            if not ctx["projection"].get("diagnostic_hypotheses"):
                return [hypotheses(1)]
            if not contexts:
                return [request("H1", "Check the path."), WAIT]
            return [WAIT]
        contexts.append(ctx)
        step = len(contexts)
        if step == 1:
            return [read("ip addr")]
        if step == 5 and case == "progress":
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[2, 2]]})]
        if step <= 5:
            line = (1, 2, 3, 1)[step - 2]
            # A different complete, empty locator adds no device material or
            # diagnosis change. The byte range is still a proven old slice.
            locator = ("query_topology", {"limit": step, "purpose": "Check topology."})
            if case == "existing_guidance":
                locator = ("search_observations", {
                    "observations": ["O1"], "query": f"absent-{step}",
                    "purpose": "Look for corroboration.",
                })
            return [window(line, line), locator]
        return [inconclusive(ctx["inbound"][0], "Insufficient evidence."), WAIT]

    def reply(ctx, payload):
        if ctx["capability"] == HVA and len(contexts) in {2, 3, 4, 5}:
            gap = "return path is known" if case == "changed_gap" and len(contexts) == 5 else (
                "return path not observed"
            )
            payload["choices"][0]["message"]["content"] = (
                f"<assessment>local path unclear</assessment><gap>{gap}</gap>"
            )

    await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "alpha\nbeta\ngamma\n"}},
        pos_wink="assist", wire_reply=reply,
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    marks = [e for e in log
             if e.get("pos_wink", {}).get("trigger") == "stalled_investigation"]
    assert bool(marks) == (case in {"stall", "existing_guidance"})
    if case == "existing_guidance":
        [mark] = marks
        assert mark["pos_wink"]["suppressed"] == "EXISTING_GUIDANCE"
        assert not any(_has_wink(ctx) for ctx in contexts)
    if case == "stall":
        [mark] = marks
        assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == [6]
        assert any(e.get("pos_wink_delivered") for e in log if e.get("turn") == mark["turn"])

@pytest.mark.parametrize("scenario", [
    "archive", "cached", "new_material", "different_range", "existing_priority", "capacity",
    "pending", "retry", "cooldown", "off",
])
async def test_hva_mixed_empty_cli_stall(tmp_path, monkeypatch, scenario):
    """Use the actual CLI/replay, committed SQLite actions, and metered SDK input."""
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    caps = {"EXAMPLE": {
        "ip addr": "alpha\nbeta\n", "ip route": "gamma\ndelta\n", "ip neigh show dev eth0": "",
        "show interfaces": "epsilon\n",
    }}
    first = [read("ip addr"), read("ip route"), read("ip neigh show dev eth0")]
    contexts = []
    intercepted = []
    cutoff = 9 if scenario in {"new_material", "different_range"} else 6
    if scenario == "pending":
        infer = loop._infer

        async def before_send(prepared, attempt, invoke):
            if prepared.context["capability"] == HVA and "pos_wink" in prepared.context:
                intercepted.append(prepared.turn)
                with store.transaction() as tx:
                    sequence = tx.record(
                        CASE, kind="system", actor=prepared.actor, reason_code="TEST_NEW_INPUT",
                    )
                    tx.enqueue(CASE, prepared.actor, sequence)
            return await infer(prepared, attempt, invoke)

        monkeypatch.setattr(loop, "_infer", before_send)

    def count(messages, _tools):
        encoded = json.dumps(messages)
        if scenario == "capacity" and (
            "pos_wink" in encoded or "investigation_guidance" in encoded
        ):
            return 8192
        return 100

    def mixed(step):
        valid = first[:2]
        if scenario == "archive":
            valid = [
                ("read_observation", {
                    "observation": oid, "byte_range": [0, len(text)],
                    "purpose": "Verify the same captured output.",
                })
                for oid, text in zip(("O1", "O2"), ("alpha\nbeta\n", "gamma\ndelta\n"), strict=True)
            ]
        empty = (first[-1][0], {**first[-1][1], "purpose": f"Recheck the open question {step}."})
        return [*valid, empty]

    def respond(ctx):
        if ctx["capability"] == GDA:
            if not ctx["projection"].get("diagnostic_hypotheses"):
                return [hypotheses(1)]
            if not contexts:
                return [request("H1", "Check the path."), WAIT]
            return [WAIT]
        assert ctx["capability"] == HVA
        if not ctx["inbound"]:
            # A queued system event can wake the verifier once more after REPORT closed the job.
            assert scenario == "pending" and ctx["events"] and not _has_wink(ctx)
            return [WAIT]
        contexts.append(ctx)
        step = len(contexts)
        if step == 1:
            return first
        if step == 4 and scenario == "new_material":
            return [read("show interfaces")]
        if step == 4 and scenario == "different_range":
            return [window(1, 1), *mixed(step)[1:]]
        if scenario == "existing_priority" and step == cutoff - 1:
            actor = ctx["instance_handle"]
            with store.transaction() as tx:
                sequence = tx.record(CASE, kind="system", actor=actor, reason_code="TEST_NEW_INPUT")
                tx.enqueue(CASE, actor, sequence)
        if step < cutoff or (scenario == "cooldown" and step == cutoff):
            return mixed(step)
        if step == cutoff and scenario == "retry":
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
        if step == cutoff and scenario == "cached":
            return [read("show interfaces")]
        return [inconclusive(ctx["inbound"][0], "The return path remains unresolved."), WAIT]

    def reply(ctx, payload):
        if ctx["capability"] == HVA:
            payload["choices"][0]["message"]["content"] = (
                "<assessment>the local path is unclear</assessment>"
                "<gap>the return path is not observed</gap>"
            )

    _, wire, reads = await run_captures(
        store, monkeypatch, respond, caps, pos_wink="off" if scenario == "off" else "assist",
        wire_reply=reply, provider_options={"provider_input_token_count": count},
    )
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        [actor] = {ctx["instance_handle"] for ctx in contexts}
        prior = loop._read_inputs(tx, CASE, actor, tx.history(CASE, actor))
    invocations = [e for e in events if e["kind"] == "invoked" and e["actor"] == actor]
    candidates = [(i, e) for i, e in enumerate(invocations, 1)
                  if e.get("pos_wink", {}).get("trigger") == "stalled_investigation"]
    assert sum(_has_wink(ctx) for ctx in wire if ctx["capability"] != HVA) == 0
    assert all("mixed_empty_cli" not in json.dumps(ctx) and "trigger_detail" not in ctx
               for ctx in contexts)
    empty = [e["result"] for e in events
             if e["kind"] == "action" and e["actor"] == actor and e["name"] == "read_cli"
             and (e.get("result") or {}).get("error_code") == "EMPTY_OUTPUT"]
    assert len(empty) >= 5 and len({r["observation_id"] for r in empty}) == len(empty)
    assert all(r["status"] == "SUCCEEDED" and r["cli_status"] == "EMPTY_OUTPUT"
               and r["truncated"] is False and r["physical_reads"] == 1 for r in empty)
    assert reads.count(("EXAMPLE", "ip neigh show dev eth0")) == len(empty)
    assert not any(e.get("pos_wink", {}).get("trigger") == "short_repeat" for e in invocations)
    from anthill.context.material_ranges import Ranges
    from anthill.context.working_set_facts import read_event

    # Independently check the actual, confirmed input of every matching round.
    # A cached delivery label alone cannot establish that either byte range was present.
    targets = set()
    for inv in invocations[cutoff - 5:cutoff - 1]:
        turn = inv["turn"]
        batch = [e for e in events if e["kind"] == "action" and e["turn"] == turn]
        assert len(batch) == 3 and batch[-1]["result"]["error_code"] == "EMPTY_OUTPUT"
        ids = []
        for action in batch[:2]:
            committed = read_event(CASE, action, Ranges(), meaningful=True)
            assert committed and committed.load and prior[turn].visible.covers(committed.load)
            ids.append((action["result"]["observation_id"], action["result"]["start_byte"],
                        action["result"]["end_byte"]))
        targets.add(tuple(ids))
    assert len(targets) == 1
    advised = [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)]
    deliveries = [e for e in events if e.get("pos_wink_delivered")]
    if scenario in {"off", "existing_priority"}:
        assert not candidates and not advised and not deliveries
        if scenario == "off":
            assert all("pos_wink" not in e for e in events)
        else:
            assert invocations[cutoff - 1]["pos_wink"]["priority_reason"] == "NEW_EVENT"
        return

    assert [i for i, _ in candidates] == ([cutoff, cutoff + 1] if scenario == "cooldown"
                                          else [cutoff])
    first_turn = candidates[0][1]["turn"]
    mark = candidates[0][1]["pos_wink"]
    assert mark["trigger"] == "stalled_investigation"
    assert mark["candidate"] and mark["last_sample"] == "MIXED_BATCH"
    assert mark["trigger_detail"] == "mixed_empty_cli"
    # No fallback score from the empty result or from mixed batches.
    assert mark["h"] is None and mark["valid"] == 0
    if scenario in {"archive", "capacity"}:
        assert mark["suppressed"] == ("EXISTING_GUIDANCE" if scenario == "archive"
                                      else "INPUT_CAPACITY")
        assert not mark["attempted"] and not advised and not deliveries
    elif scenario == "pending":
        assert intercepted == [first_turn] and mark["attempted"]
        assert not advised and not deliveries
        assert any(e.get("pos_wink_suppression") == "NEW_PENDING_INPUT"
                   for e in events if e.get("turn") == first_turn)
    elif scenario == "retry":
        assert mark["attempted"] and advised == [cutoff] and not deliveries
        assert sum(e["kind"] == "retry" and e.get("reason_code") == "LLM_INPUT_LIMIT"
                   for e in events if e.get("turn") == first_turn) == 1
    else:
        assert mark["attempted"] and advised == [cutoff]
        [delivery] = deliveries
        assert delivery["turn"] == first_turn
        ctx = contexts[cutoff - 1]
        guidance = (ctx.get("pos_wink", {}).get("guidance"),
                    ctx.get("repetition_feedback", {}).get("investigation_guidance"))
        [tip] = [text for text in guidance if text]
        assert "assessment and open gap have stayed the same" in tip
        assert "undetermined is valid" in tip
        if scenario == "cooldown":
            cooled = candidates[1][1]["pos_wink"]
            assert cooled["suppressed"] == "COOLDOWN" and not cooled["attempted"]
        if scenario == "cached":
            assert any(e["kind"] == "action" and e["name"] == "read_cli"
                       and e["outcome"] == "EXECUTED"
                       and (e.get("result") or {}).get("text") == "epsilon\n"
                       for e in events if e.get("turn") == first_turn)
        assert any(e.get("name") == "report" and e.get("outcome") == "ACCEPTED"
                   for e in events if e.get("actor") == actor)


def _visible_skill_fixture(tmp_path, monkeypatch):
    from anthill.host import executor
    from anthill.knowledge.skills import SkillRegistry

    library = tmp_path / "library" / "procedure"
    library.mkdir(parents=True)
    skill_body = "Synthetic diagnostic procedure."
    (library / "SKILL.md").write_text(
        "---\nskill_id: test.procedure\nkind: diagnostic\nversion: 1\nsummary: test\n---\n"
        + skill_body, encoding="utf-8",
    )
    registry = SkillRegistry.from_directory(library.parent)
    monkeypatch.setattr(executor, "DEFAULT_SKILL_REGISTRY", registry)
    return ("load_skill", {"skill_id": "test.procedure"}), skill_body

@pytest.mark.parametrize("scenario", [
    "assist", "interleaved", "off", "capacity", "pending", "retry", "capacity_rejected",
    "cooldown", "limit", "existing_guidance", "no_flag", "requests",
])
async def test_hva_visible_skill_read_repeat(tmp_path, monkeypatch, scenario):
    from anthill.host.pos_wink import _receipts
    from anthill.knowledge.tools import skill_identity

    load, skill_body = _visible_skill_fixture(tmp_path, monkeypatch)
    captures = {"EXAMPLE": {
        "ip addr": "first captured line\n", "ip route": "second captured line\n",
        "show interfaces": "third captured line\n",
    }}
    commands = tuple(captures["EXAMPLE"])
    store = SQLiteDomainStore(tmp_path / "skills.db")
    gda_steps = 0
    contexts, submitted, wire_positions, cancelled = [], [], [], []
    if scenario == "retry":
        monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.001, 0.002))
    if scenario == "pending":
        infer = loop._infer

        async def with_pending(prepared, attempt, invoke):
            if prepared.context["capability"] == HVA and "pos_wink" in prepared.context:
                cancelled.append(prepared.turn)
                with store.transaction() as tx:
                    seq = tx.record(
                        CASE, kind="system", actor=prepared.actor, reason_code="TEST_INPUT",
                    )
                    tx.enqueue(CASE, prepared.actor, seq)
            return await infer(prepared, attempt, invoke)

        monkeypatch.setattr(loop, "_infer", with_pending)

    def count(messages, _tools):
        encoded = json.dumps(messages)
        lacks_room = scenario in {"capacity", "no_flag"} or (
            scenario == "existing_guidance" and len(contexts) == 3
        )
        return 8192 if lacks_room and (
            "pos_wink" in encoded or "investigation_guidance" in encoded
        ) else 100

    def respond(ctx):
        nonlocal gda_steps
        if ctx["capability"] == GDA:
            gda_steps += 1
            if gda_steps == 1:
                return [hypotheses(1)]
            if gda_steps == 2:
                first = request("H1", "Review the first assignment.")
                if scenario == "requests":
                    return [first, request("H1", "Review the next assignment."), WAIT]
                return [first] if scenario == "interleaved" else [first, WAIT]
            if scenario == "interleaved" and len(contexts) < 4:
                return [("list_commands", {"device": "EXAMPLE"})]
            return [WAIT]
        assert ctx["capability"] == HVA
        if not ctx["inbound"]:
            # The pending notice may wake an HVA after its report closes the assignment.
            assert scenario == "pending" and ctx["events"] and not _has_wink(ctx)
            return [WAIT]
        [rid] = ctx["inbound"]
        contexts.append(ctx)
        wire_positions.append(len(submitted) - 1)
        step = len(contexts)
        if scenario == "requests":
            if sum(item["inbound"] == [rid] for item in contexts) <= 2:
                return [load, read(commands[0])]
        elif scenario == "limit":
            if step <= 10:
                episode = min((step - 1) // 3, len(commands) - 1)
                return [load, read(commands[episode])]
        elif scenario == "no_flag":
            if step <= 6:
                return [load, read(commands[0])]
        elif scenario == "existing_guidance":
            if step == 1:
                return [load, read(commands[0])]
            if step <= 4:
                return [load, window(1, 1)]
        elif step <= 3 or (scenario == "cooldown" and step == 4):
            return [load, read(commands[0])]
        elif scenario == "retry" and step == 4:
            return httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}})
        elif scenario == "capacity_rejected" and step == 4:
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
        elif scenario in {"assist", "interleaved"} and step == 4:
            return [read(commands[1])]
        elif scenario in {"assist", "interleaved"} and step == 5:
            return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
        return [inconclusive(rid, "Independent evidence is insufficient."), WAIT]

    await run_captures(
        store, monkeypatch, respond, captures, submitted=submitted,
        pos_wink="off" if scenario == "off" else "assist",
        provider_options={"provider_input_token_count": count},
    )
    [actor] = {ctx["instance_handle"] for ctx in contexts}
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        history = tx.history(CASE, actor)
        inputs = loop._read_inputs(tx, CASE, actor, history)
        inv = [e for e in events if e["kind"] == "invoked" and e.get("actor") == actor]
        batches = {actions[0]["turn"]: (reply, actions) for reply, actions in history if actions}
        if scenario != "requests":
            first = batches[inv[0]["turn"]][1]
            assert [e["name"] for e in first] == ["load_skill", "read_cli"]
            assert first[0]["result"]["status"] == "LOADED"
            assert first[1]["result"]["physical_reads"] == 1
            assert not (inv[0]["basis"] or {}).get("visible_skills")
            keys = []
            for i in (1, 2):
                turn = inv[i]["turn"]
                reply, actions = batches[turn]
                [skill, readback] = actions
                identity = skill_identity(skill["result"])
                assert skill["outcome"] == "EXECUTED"
                assert skill["result"]["status"] == "ALREADY_VISIBLE"
                assert identity[3] is None and skill["result"]["version_verified"] is False
                assert list(identity) in inv[i]["basis"]["visible_skills"]
                assert sum(skill_body in m["content"] for m in
                           submitted[wire_positions[i]]["messages"] if m["role"] == "tool") == 1
                rows, fresh = _receipts(
                    tx, CASE, reply["tool_calls"], actions, inputs[turn], loop._available,
                )
                assert rows[0] is None and not fresh and not inputs[turn].supplement
                proven = rows[1]
                assert proven and proven.complete and proven.seen and proven.repeat
                assert not (proven.restored or proven.refresh or proven.blocked)
                assert readback["outcome"] == "EXECUTED"
                keys.append((identity, proven.result))
            assert keys[0] == keys[1]
            if scenario == "no_flag":
                [pos] = [i for i in range(3, 6) if any(
                    e["name"] == "read_cli"
                    and e["result"].get("raw_delivery") == "ALREADY_VISIBLE"
                    and "_redelivered" not in e["result"]
                    for e in batches[inv[i]["turn"]][1]
                )]
                _, actions = batches[inv[pos]["turn"]]
                result = actions[-1]["result"]
                span = loop.Span(loop.Source(
                    CASE, result["observation_id"], result["_archive_digest"], result["stream"],
                ), result["start_byte"], result["end_byte"])
                assert inputs[inv[pos]["turn"]].visible.covers(loop.Ranges([span]))

    chosen = [(i, e) for i, e in enumerate(inv, 1)
              if e.get("pos_wink", {}).get("candidate")]
    advised = [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)]
    delivered = [e["turn"] for e in events if e.get("pos_wink_delivered")]
    if scenario in {"off", "requests"}:
        assert not chosen and not advised and not delivered
        if scenario == "off":
            assert all("pos_wink" not in e for e in events)
        else:
            assert [ctx["inbound"][0] for ctx in contexts] == ["Q1"] * 3 + ["Q2"] * 3
            scopes = {rid: {e.get("pos_wink", {}).get("scope") for e in inv
                           if e.get("bindings", {}).get("report") == rid} - {None}
                      for rid in ("Q1", "Q2")}
            assert len(scopes["Q1"]) == len(scopes["Q2"]) == 1
            assert scopes["Q1"].isdisjoint(scopes["Q2"])
            assert sum(e.get("name") == "report" and e.get("outcome") == "ACCEPTED"
                       for e in events if e.get("actor") == actor) == 2
        return
    assert inv[3]["pos_wink"]["last_sample"] == "MIXED_BATCH"
    expected = {
        "cooldown": [4, 5], "limit": [4, 7, 11], "existing_guidance": [4, 5],
        "no_flag": [4, 5, 6, 7],
    }
    assert [i for i, _ in chosen] == expected.get(scenario, [4])
    for _, event in chosen:
        mark = event["pos_wink"]
        assert mark["trigger"] == "short_repeat" and mark["candidate"]
        assert mark["trigger_detail"] == "mixed_visible_skill_read"
        assert mark["last_sample"] == "MIXED_BATCH"
        assert mark["valid"] == 0 and all(mark[key] is None for key in ("h", "s", "pattern"))
    assert all("mixed_visible_skill_read" not in json.dumps(ctx) for ctx in contexts)
    first_turn = chosen[0][1]["turn"]
    if scenario in {"capacity", "existing_guidance", "no_flag"}:
        reasons = [e["pos_wink"]["suppressed"] for _, e in chosen]
        if scenario == "no_flag":
            assert reasons == ["INPUT_CAPACITY"] * 2 + ["EXISTING_GUIDANCE"] * 2
        else:
            assert reasons == (["INPUT_CAPACITY"] if scenario == "capacity"
                               else ["INPUT_CAPACITY", "EXISTING_GUIDANCE"])
        assert not any(e["pos_wink"]["attempted"] for _, e in chosen)
        assert not advised and not delivered
    elif scenario == "pending":
        assert cancelled == [first_turn] and chosen[0][1]["pos_wink"]["attempted"]
        assert not advised and not delivered
        assert any(e.get("pos_wink_suppression") == "NEW_PENDING_INPUT"
                   for e in events if e.get("turn") == first_turn)
    elif scenario in {"retry", "capacity_rejected"}:
        assert advised == [4] and chosen[0][1]["pos_wink"]["attempted"]
        assert not delivered
        if scenario == "retry":
            assert sum(e["kind"] == "retry" and e.get("reason_code") == "PROVIDER_ERROR"
                       for e in events if e.get("turn") == first_turn) == 1
            assert any(e.get("name") == "report" and e.get("outcome") == "ACCEPTED"
                       for e in events if e.get("actor") == actor)
        else:
            assert any(e["kind"] == "provider_failure"
                       and e["payload"]["reason_code"] == "LLM_INPUT_LIMIT" for e in events)
            assert not any(e["kind"] == "retry" for e in events)
    else:
        shown = [4, 7] if scenario == "limit" else [4]
        assert advised == shown
        assert delivered == [e["turn"] for i, e in chosen if i in shown]
        assert all(e["pos_wink"]["attempted"] is (i in shown) for i, e in chosen)
        if scenario in {"cooldown", "limit"}:
            assert chosen[-1][1]["pos_wink"]["suppressed"] == (
                "COOLDOWN" if scenario == "cooldown" else "REMINDER_LIMIT"
            )
        for i in shown:
            ctx = contexts[i - 1]
            tips = (ctx.get("pos_wink", {}).get("guidance"),
                    ctx.get("repetition_feedback", {}).get("investigation_guidance"))
            [tip] = [value for value in tips if value]
            assert "The repeated check added no material." in tip
            assert skill_body not in tip
        if scenario in {"assist", "interleaved"}:
            followup = []
            for event in inv[3:6]:
                actions = batches[event["turn"]][1]
                followup.append([(row["name"], row["outcome"]) for row in actions])
            assert followup == [[("read_cli", "EXECUTED")], [("record_evidence", "EXECUTED")],
                                [("report", "ACCEPTED"), ("wait", "ACCEPTED")]]
        if scenario == "interleaved":
            eligible_turns = {e["turn"] for e in inv[1:3]}
            positions = [i for i, e in enumerate(events)
                         if e["kind"] == "invoked" and e["turn"] in eligible_turns]
            assert any(e["kind"] == "invoked" and e["actor"] != actor
                       for e in events[positions[0] + 1:positions[1]])


@pytest.mark.parametrize("role", ["diagnosis.general", "diagnosis.scoping"])
async def test_owner_visible_skill_read_stays_outside_hva_path(tmp_path, monkeypatch, role):
    from test_scoping_handoff import PARTIAL

    load, _ = _visible_skill_fixture(tmp_path, monkeypatch)
    store = SQLiteDomainStore(tmp_path / "owner.db")
    count = 0

    def respond(ctx):
        nonlocal count
        assert not _has_wink(ctx)
        if ctx.get("handoff"):
            return [PARTIAL]
        if ctx["capability"] == role:
            count += 1
            if count <= 3:
                return [load, read("ip addr")]
        return [WAIT]

    await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "synthetic capture\n"}},
        root=role, pos_wink="assist",
    )
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
    assert count >= 4
    assert [e["result"]["status"] for e in events
            if e["kind"] == "action" and e["name"] == "load_skill"] == [
        "LOADED", "ALREADY_VISIBLE", "ALREADY_VISIBLE",
    ]
    assert not any(e.get("pos_wink", {}).get("trigger_detail") == "mixed_visible_skill_read"
                   or e.get("pos_wink_delivered") for e in events)
