"""PoS/Wink remains advisory on the real Host and scripted SDK wire."""

import json
from collections import Counter
from re import sub

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive

from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.working_set_facts import read_event
from anthill.host import loop
from anthill.host.legacy_contract import canonical_material
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def window(first, last, oid="O1"):
    return "read_observation", {"observation_id": oid, "line_range": [first, last]}


def _has_wink(ctx):
    return bool(
        ctx.get("pos_wink") or ctx.get("repetition_feedback", {}).get("investigation_guidance")
    )


@pytest.mark.parametrize(
    "mode",
    ["off", "shadow", "assist", "capacity", "retry", "priority", "refute"],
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
        if mode == "capacity" and "pos_wink" in json.loads(messages[-1]["content"]):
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
            reports.extend(
                e["message"] for e in ctx["events"] if e.get("message", {}).get("verdict")
            )
            if mode == "refute" and reports and not attempted_support:
                attempted_support = True
                return [
                    (
                        "save_diagnosis",
                        {
                            "kind": "CONCLUDE",
                            "hypothesis": "H1@1",
                            "reports": [reports[-1]["message_id"]],
                            "summary": "Blocked link.",
                            "locations": [
                                {
                                    "device": "EXAMPLE",
                                    "object": "link",
                                    "fault_kind": "OPERATIONAL",
                                    "references": ["C1@1"],
                                }
                            ],
                        },
                    )
                ]
            if any(
                r["name"] == "save_diagnosis" and ctx["projection"].get("current_result_ref")
                for r in feedback
            ):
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
                return [
                    (
                        "update_claim",
                        {
                            "claims": [
                                {
                                    "statement": "The second read confirms the link was open.",
                                    "sources": ["E1"],
                                    "relations": [
                                        {
                                            "relation": "REFUTES",
                                            "target": "H1@1",
                                            "reason": "The alleged blockage is absent.",
                                        }
                                    ],
                                }
                            ]
                        },
                    )
                ]
            if step == 7:
                return [
                    (
                        "report",
                        {
                            "request_id": rid,
                            "references": ["C1"],
                            "coverage": "PARTIAL",
                            "verdict": "REFUTED",
                            "reason": "The observed path was open.",
                        },
                    ),
                    WAIT,
                ]
        return [inconclusive(rid, "A necessary condition remains unobserved."), WAIT]

    result, _, _ = await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": "archived data\nnew line\n"}},
        pos_wink=mode if mode in {"off", "shadow"} else "assist",
        provider_options={"provider_input_token_count": count_input},
    )
    assert result.status == "ABSTAINED"
    advised = [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)]
    # Both lines were visible in the first CLI result. Changing lines adds no material.
    assert advised == {"assist": [4, 5], "retry": [4, 6], "refute": [4, 5]}.get(mode, [])
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
    reads = [e for e in events if e.get("name") == "read_observation" and e["kind"] == "action"]
    assert len(reads) == 3 and all(e["outcome"] == "EXECUTED" for e in reads)
    marks = [e["pos_wink"] for e in events if e.get("pos_wink", {}).get("candidate")]
    assert len(marks) == (0 if mode == "off" else 1)
    delivered = [e for e in events if e.get("pos_wink_delivered")]
    assert len(delivered) == {"assist": 2, "refute": 2, "retry": 1}.get(mode, 0)
    if mode == "shadow":
        assert marks[0]["suppressed"] == "SHADOW_ONLY"
    if mode == "capacity":
        assert marks[0]["suppressed"] == "INPUT_CAPACITY"
    if mode == "priority":
        assert any(e.get("pos_wink_suppression") == "PRIORITY_OR_AUTHORITY_CHANGED" for e in events)
    if mode == "retry":
        assert (
            sum(e["kind"] == "retry" and e.get("reason_code") == "LLM_INPUT_LIMIT" for e in events)
            == 1
        )
    if mode == "refute":
        assert [r["verdict"] for r in reports] == ["REFUTED"]
        assert any(
            e.get("name") == "save_diagnosis" and e.get("feedback", {}).get("status") == "FAILED"
            for e in events
        )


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
                store,
                stub,
                respond,
                {"EXAMPLE": {"ip addr": "archived data\nnew line\n"}},
                pos_wink=mode,
                submitted=wires,
            )
        with store.transaction(write=False) as tx:
            events = tx.diagnosis_events(CASE)
            budget = tx.budget(CASE)[1]
            metered = {str(key): budget.remaining(key) for key in budget.limits}
        usage = [
            row["payload"].get("usage_tokens")
            for row in events
            if row["kind"] == "provider_response"
        ]
        assert sum(bool(e.get("pos_wink", {}).get("candidate")) for e in events) == (
            mode == "shadow"
        )
        assert not any(e.get("pos_wink_delivered") for e in events)

        ids = {}

        def stable_id(match):
            return ids.setdefault(match[0], f"<id-{len(ids) + 1}>")

        # Capture times and native invocation and communication IDs vary between runs.
        normalized = [
            json.loads(
                sub(
                    r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])|m:[A-Za-z0-9_-]{12}|\d{4}-\d\d-\d\dT[0-9:.]+(?:Z|\+00:00)",
                    stable_id,
                    json.dumps(wire, sort_keys=True),
                )
            )
            for wire in wires
        ]
        decision = result.diagnosis_result.diagnostic_decision if result.diagnosis_result else None
        return normalized, metered, usage, reads, result.status, decision

    assert await run("off") == await run("shadow")


@pytest.mark.parametrize(
    "case", ["stall", "search", "existing_guidance", "changed_gap", "progress"]
)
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
                return [
                    window(line, line),
                    ("query_topology", {"limit": 1, "purpose": "Check topology."}),
                ]
            if case == "search":
                locator = (
                    "search_observations",
                    {
                        "observation_ids": ["O1"],
                        "query": "absent",
                        "purpose": "Look for corroboration.",
                    },
                )
            return [window(line, line), locator]
        return [inconclusive(ctx["inbound"][0], "Insufficient evidence."), WAIT]

    def reply(ctx, payload):
        if ctx["capability"] == HVA and len(contexts) in {2, 3, 4, 5}:
            gap = (
                "return path is known"
                if case == "changed_gap" and len(contexts) == 5
                else ("return path not observed")
            )
            payload["choices"][0]["message"]["content"] = (
                f"<assessment>local path unclear</assessment><gap>{gap}</gap>"
            )

    await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": "alpha\nbeta\ngamma\n"}},
        pos_wink="assist",
        wire_reply=reply,
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    # Reused searches now supply three valid idle samples, so scoring fires
    # before the four-assessment fallback.
    trigger = "Static" if case == "search" else "stalled_investigation"
    marks = [e for e in log if e.get("pos_wink", {}).get("trigger") == trigger]
    if case == "search":
        assert marks[0]["pos_wink"]["valid"] == 3
    assert bool(marks) == (case in {"stall", "search", "existing_guidance"})
    if case == "existing_guidance":
        [mark] = marks
        assert mark["pos_wink"]["attempted"]
        assert contexts[-1]["report_opportunity"]
    if case in {"stall", "search", "existing_guidance"}:
        [mark] = marks
        assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == [6]
        assert any(e.get("pos_wink_delivered") for e in log if e.get("turn") == mark["turn"])


@pytest.mark.parametrize(
    "scenario",
    [
        "default",
        "archive",
        "cached",
        "new_material",
        "different_range",
        "existing_priority",
        "capacity",
        "pending",
        "retry",
        "cooldown",
        "off",
    ],
)
async def test_hva_mixed_empty_cli_stall(tmp_path, monkeypatch, scenario):
    """Use the actual CLI/replay, committed SQLite actions, and metered SDK input."""
    # Exercise ordinary stall feedback both alongside Wink and independently.
    if scenario not in {"default", "archive", "existing_priority", "off"}:
        monkeypatch.setattr(loop, "STALL_ROUNDS", 10)
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    caps = {
        "EXAMPLE": {
            "ip addr": "alpha\nbeta\n",
            "ip route": "gamma\ndelta\n",
            "ip neigh show dev eth0": "",
            "show interfaces": "epsilon\n",
        }
    }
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
                        CASE,
                        kind="system",
                        actor=prepared.actor,
                        reason_code="TEST_NEW_INPUT",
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
            valid = [window(1, 2, oid) for oid in ("O1", "O2")]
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
        store,
        monkeypatch,
        respond,
        caps,
        pos_wink="off" if scenario == "off" else "assist",
        wire_reply=reply,
        provider_options={"provider_input_token_count": count},
    )
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        [actor] = {ctx["instance_handle"] for ctx in contexts}
        prior = loop._read_inputs(tx, CASE, actor, tx.history(CASE, actor))
    invocations = [e for e in events if e["kind"] == "invoked" and e["actor"] == actor]
    candidates = [
        (i, e)
        for i, e in enumerate(invocations, 1)
        if e.get("pos_wink", {}).get("trigger") == "stalled_investigation"
    ]
    assert sum(_has_wink(ctx) for ctx in wire if ctx["capability"] != HVA) == 0
    assert all(
        "mixed_empty_cli" not in json.dumps(ctx) and "trigger_detail" not in ctx for ctx in contexts
    )
    with store.transaction(write=False) as tx:
        observations = {o.observation_id: o for o in tx.observations(CASE)}
    empty = [
        e
        for e in events
        if e["kind"] == "action"
        and e["actor"] == actor
        and e["name"] == "read_cli"
        and observations[e["feedback"]["observation_id"]].error == "EMPTY_OUTPUT"
    ]
    assert len(empty) >= 5 and len({e["feedback"]["observation_id"] for e in empty}) == len(empty)
    assert all(
        e["feedback"]["status"] == "SUCCEEDED"
        and e["feedback"]["command_status"] == "FAILED"
        and e["feedback"]["truncated"] is False
        and e["runtime_facts"]["physical_reads"]
        for e in empty
    )
    assert reads.count(("EXAMPLE", "ip neigh show dev eth0")) == len(empty)
    assert not any(e.get("pos_wink", {}).get("trigger") == "short_repeat" for e in invocations)

    # Independently check the actual, confirmed input of every matching round.
    # A cached delivery label alone cannot establish that either byte range was present.
    targets = set()
    for inv in invocations[cutoff - 5 : cutoff - 1]:
        turn = inv["turn"]
        batch = [e for e in events if e["kind"] == "action" and e["turn"] == turn]
        assert len(batch) == 3 and batch[-1] in empty

        ids = []
        for action in batch[:2]:
            if action["feedback"]["status"] == "UNCHANGED":
                [row] = action["runtime_facts"]["reuse_ranges"]
                load = Ranges(
                    [
                        Span(
                            Source(
                                CASE, row["observation_id"], row["_archive_digest"], row["stream"]
                            ),
                            row["start_byte"],
                            row["end_byte"],
                        )
                    ]
                )
            else:
                load = read_event(CASE, action, Ranges(), meaningful=True).load
            current = canonical_material(load, observations)
            assert current and canonical_material(prior[turn].visible, observations).covers(current)
            ids.append(tuple(current.spans))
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

    assert [i for i, _ in candidates] == (
        [cutoff, cutoff + 1] if scenario == "cooldown" else [cutoff]
    )
    first_turn = candidates[0][1]["turn"]
    mark = candidates[0][1]["pos_wink"]
    assert mark["trigger"] == "stalled_investigation"
    assert mark["candidate"] and mark["last_sample"] == "MIXED_BATCH"
    assert mark["trigger_detail"] == "mixed_empty_cli"
    # No fallback score from the empty result or from mixed batches.
    assert mark["h"] is None and mark["valid"] == 0
    if scenario == "capacity":
        assert mark["suppressed"] == "INPUT_CAPACITY"
        assert not mark["attempted"] and not advised and not deliveries
    elif scenario == "pending":
        assert intercepted == [first_turn] and mark["attempted"]
        assert not advised and not deliveries
        assert any(
            e.get("pos_wink_suppression") == "NEW_PENDING_INPUT"
            for e in events
            if e.get("turn") == first_turn
        )
    elif scenario == "retry":
        assert mark["attempted"] and advised == [cutoff] and not deliveries
        assert (
            sum(
                e["kind"] == "retry" and e.get("reason_code") == "LLM_INPUT_LIMIT"
                for e in events
                if e.get("turn") == first_turn
            )
            == 1
        )
    else:
        assert mark["attempted"]
        expected = [i for i, _ in candidates]
        if scenario == "different_range":
            # Different ranges delay the PoS pattern but add no new bytes.
            expected = [7, 8, 9]
            for i in expected:
                wink = contexts[i - 1]["pos_wink"]
                assert wink["no_progress_rounds"] == i - 2
                assert invocations[i - 1]["pos_wink"]["host_triggered"]
                if i < cutoff:
                    assert "pattern" not in wink
                    assert "different investigation strategy" in wink["guidance"]
                else:
                    assert wink["pattern"] == "stalled_investigation"
        assert advised == expected
        assert [e["turn"] for e in deliveries] == [invocations[i - 1]["turn"] for i in expected]
        if scenario in {"archive", "default"}:
            assert contexts[cutoff - 1]["report_opportunity"]
        ctx = contexts[cutoff - 1]
        guidance = (
            ctx.get("pos_wink", {}).get("guidance"),
            ctx.get("repetition_feedback", {}).get("investigation_guidance"),
        )
        [tip] = [text for text in guidance if text]
        assert "assessment and open gap have stayed the same" in tip
        assert "undetermined is valid" in tip
        if scenario == "cooldown":
            cooled = candidates[1][1]["pos_wink"]
            assert cooled["attempted"] and "suppressed" not in cooled
        if scenario == "cached":
            assert any(
                e["kind"] == "action"
                and e["name"] == "read_cli"
                and e["outcome"] == "EXECUTED"
                and e["feedback"].get("text") == "epsilon\n"
                for e in events
                if e.get("turn") == first_turn
            )
        assert any(
            e.get("name") == "report" and e.get("outcome") == "ACCEPTED"
            for e in events
            if e.get("actor") == actor
        )
