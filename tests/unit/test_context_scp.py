"""SCP v1: exercise full serialized request bodies without sending them."""

from dataclasses import replace
from hashlib import sha256
from json import dumps, loads

import httpx
import pytest

from anthill.context.scp import (
    Budget,
    ContextCapacityExceeded,
    Delivery,
    Window,
    fit_capacity,
    input_budget,
)
from anthill.evidence.observation_records import RawOutputRef
from anthill.evidence.proposals import ReadObservation
from anthill.evidence.receipts import Receipt

SCOPE = ("case", "diagnosis.verifier", "request:1")
TOOLS = [{"type": "function", "function": {
    "name": "read_observation", "parameters": ReadObservation.model_json_schema(),
}}]


def window(name, text, start=0, end=None, epoch="epoch1", **options):
    blob = text.encode()
    end = len(blob) if end is None else end
    digest = sha256(blob).hexdigest()
    part = blob[start:end]
    raw = RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(blob))
    receipt = Receipt("case", name, "stdout", start, end, digest, sha256(part).hexdigest(),
                      raw, "CURRENT", (epoch,), 1)
    return Window(SCOPE, receipt, part.decode(), **options)


def delivery(w, first=1, last=None, *, resident=True, span=None):
    r = w.receipt
    return Delivery(w.scope, r.source, span or (r.start, r.end), first, last, resident)


def assemble(rows):
    # The same HTTPX JSON encoding as the SDK. No client, transport or network call.
    messages: list[dict] = [{"role": "system", "content": "Original task and explicit assignment."}]
    if rows:
        calls = [{"type": "function", "id": str(i), "function": {
            "name": "read_observation", "arguments": '{"observation":"authorized"}',
        }} for i in range(len(rows))]
        messages.append({"role": "assistant", "content": "Unresolved.", "tool_calls": calls})
        for i, row in enumerate(rows):
            messages.append({"role": "tool", "tool_call_id": str(i), "content": dumps(
                {"outcome": "EXECUTED", "payload": row}, ensure_ascii=False,
            )})
    messages.append({"role": "user", "content": dumps({
        "skill": "Loaded skill.", "graph": ["competing cause", "counterevidence"],
        "results": ["saved RCA"], "feedback": ["earlier denial"],
    })})
    return httpx.Request("POST", "https://offline.invalid/v1/chat/completions", json={
        "model": "offline", "messages": messages, "tools": TOOLS, "max_tokens": 512,
    }).content


def project(*windows, previous=None, measure=None, **options):
    if previous is None:
        previous = [delivery(w) for w in windows if not w.incoming]
    options.setdefault("scope", SCOPE)
    options.setdefault("opportunity", 8)
    options.setdefault("budget", Budget())
    options.setdefault("authorize", lambda _: "CURRENT")
    # Synthetic token counts deliberately differ from UTF-8 byte counts.
    return fit_capacity(windows, previous=previous, assemble=assemble,
                        measure=measure or (lambda raw: len(raw.decode())), **options)


def test_default_retain_canonical_body_preserves_distinct_receipts_versions_and_actions():
    text = "abcdefghi"
    first = window("obs:a", text, 0, 6, covered=((0, 5),))
    overlap = window("obs:a", text, 3, 9)
    other = window("obs:b", text)
    revised = window("obs:a", text, epoch="epoch2")
    plan = project(first, overlap, first, other, revised)
    assert not plan.changes and first.text == text[:6]
    assert [p["text"] for row in plan.rows for p in row.get("parts", ())] == [
        "abcdef", "ghi", text, text,
    ]
    assert plan.rows[2]["granularity"] == "REFERENCE" and "omitted" not in plan.rows[2]
    wire = loads(plan.request)
    assert wire["tools"] == TOOLS and len(plan.request) == plan.usage.bytes
    assert [call["id"] for call in wire["messages"][1]["tool_calls"]] == [
        msg["tool_call_id"] for msg in wire["messages"] if msg["role"] == "tool"
    ]
    assert plan == project(first, overlap, first, other, revised)


def test_tiers_protect_incoming_and_proofs_and_stop_on_first_fit():
    entries = [
        window("new", "N" * 1000, incoming="NEW"),
        window("proof", "P" * 1000, required=((0, 1000),)),
        window("fresh", "F" * 1000, direct=((0, 1000),)),
        window("active", "A" * 1000, direct=((0, 1000),)),
        window("other", "O" * 1000),
    ]
    prior = [delivery(w, first=6 if i == 2 else 1) for i, w in enumerate(entries) if i]
    full = project(*entries, previous=prior)
    assert [row["tier"] for row in full.audit] == [0, 1, 2, 3, 4]
    for count in (1, 2, 3):
        budget = Budget(bytes=full.usage.bytes - (count - 1) * 1000 - 1)
        plan = project(*entries, previous=prior, budget=budget)
        assert [row["tier"] for row in plan.changes] == [4, 3, 2][:count]
        assert budget.bytes is not None
        for change in plan.changes:
            assert change["before"].bytes > budget.bytes >= plan.usage.bytes
            assert change["after"].bytes < change["before"].bytes
            assert change["after"].tokens <= change["before"].tokens
        assert b"saved RCA" in plan.request and b"counterevidence" in plan.request
    with pytest.raises(ContextCapacityExceeded) as blocked:
        project(*entries, previous=prior, budget=Budget(bytes=1))
    assert [r[2] for r in blocked.value.protected] == [0, 1]
    assert blocked.value.over == ("bytes",)


@pytest.mark.parametrize("grace", [1, 3, 5])
def test_grace_uses_only_confirmed_local_opportunities_and_exact_coverage(grace):
    raw = window("cfg", "X" * 1500, covered=((0, 20),), direct=((0, 20),))
    facts = [delivery(raw, first=3)]
    before = project(raw, previous=facts, opportunity=3+grace, grace=grace)
    assert [(r["range"], r["tier"]) for r in before.audit] == [
        ((0, 20), 3), ((20, 1500), 2),
    ]
    with pytest.raises(ContextCapacityExceeded):
        project(raw, previous=facts, opportunity=3+grace, grace=grace, budget=Budget(tokens=0))
    assert before == project(raw, previous=facts, opportunity=3+grace, grace=grace)
    later = project(raw, previous=facts, opportunity=4+grace, grace=grace)
    assert [r["tier"] for r in later.audit] == [3, 4]
    assert later.request == before.request and not later.changes
    assert facts == [delivery(raw, first=3)]


def test_overlap_restoration_does_not_restart_old_grace_or_expand_unrequested_bytes():
    large = window("a", "0123456789", incoming="RESTORED")
    old = delivery(large, first=1, resident=False, span=(2, 8))
    plan = project(large, previous=[old])
    assert [(r["range"], r["tier"], r["first"]) for r in plan.audit] == [
        ((0, 2), 0, None), ((2, 8), 0, 1), ((8, 10), 0, None),
    ]
    # Only the caller can confirm the prior attempt. No confirmation means no expansion.
    resident = replace(large, incoming=None)
    assert "parts" not in project(resident, previous=[old]).rows[0]
    confirmed = [
        delivery(large, first=r["first"] or 8, span=r["range"]) for r in plan.audit
    ]
    following = project(resident, opportunity=9, previous=confirmed)
    assert [r["tier"] for r in following.audit] == [2, 4, 2]
    assert all(r["last_use"] is None for r in following.audit)


def test_same_tier_uses_last_use_then_actual_net_savings_then_stable_id():
    a = window("a", "A" * 500)
    b = window("b", "B" * 500)
    big = window("c", "C" * 1300)

    def first(*items, prior=None):
        full = project(*items, previous=prior)
        plan = project(*items, previous=prior, budget=Budget(bytes=full.usage.bytes-1))
        [step] = plan.changes
        return plan.rows[step["slot"]]["observation"]

    assert first(a, b) == first(b, a) == "a"
    assert first(a, big) == "c"
    assert first(a, big, prior=[delivery(a), delivery(big, last=6)]) == "a"
    # JSON escaping, not the length of the input string, decides net savings.
    escaped = window("d", '"' * 350)
    assert first(a, escaped) == "d"


def test_full_request_overages_compare_tokens_or_bytes_and_disallow_regressions():
    a, b = window("a", "A" * 500), window("b", "网" * 250)
    full = project(a, b)
    assert input_budget(window=5000, reserve=512, margin=88, provider=4500, host=4800,
                        max_bytes=32000) == Budget(tokens=4400, bytes=32000)
    token_limit = full.usage.tokens - 1
    byte_limit = full.usage.bytes - 1
    assert project(a, b, budget=Budget(token_limit, byte_limit)).changes[0]["slot"] == 0
    assert project(a, b, budget=Budget(bytes=byte_limit)).changes[0]["slot"] == 1
    with pytest.raises(ContextCapacityExceeded) as blocked:
        project(a, b, budget=Budget(bytes=byte_limit),
                measure=lambda req: 2 if b"REFERENCE" in req else 1)
    assert not blocked.value.changes
    assert blocked.value.usage.bytes == len(full.request)
    with pytest.raises(ContextCapacityExceeded):
        project(budget=Budget(bytes=len(assemble(()))-1))


def test_granular_downgrade_preserves_recovery_and_does_not_autofill():
    w = window("a", "L"*400 + "A"*400 + "R"*400, anchors=((400, 800),))
    full = project(w)
    partial = project(w, budget=Budget(bytes=full.usage.bytes-1))
    [row] = partial.rows
    assert row["granularity"] == "SLICES" and row["partial"]
    assert row["parts"] == [{"byte_range": (400, 800), "text": "A"*400}]
    assert row["omitted"] == [(0, 400), (800, 1200)]
    folded = project(w, budget=Budget(bytes=partial.usage.bytes-1))
    assert len(folded.changes) == 2
    assert folded.rows[0]["restore"] == "read_observation"
    assert folded.rows[0]["granularity"] == "REFERENCE"
    assert project(w, previous=[delivery(w, resident=False)]).request == folded.request
    resumed = project(w, previous=[delivery(w, span=(400, 800))])
    assert resumed.request == partial.request


def test_required_proof_not_entire_configuration_and_unsafe_boundary_protects_whole():
    w = window("a", "L"*600 + "P"*50 + "R"*600, required=((600, 650),))
    partial = project(w, budget=Budget(bytes=project(w).usage.bytes-800))
    assert partial.rows[0]["parts"] == [{"byte_range": (600, 650), "text": "P"*50}]
    unsafe = window("b", "网"*1000, required=((1, 4),))
    with pytest.raises(ContextCapacityExceeded) as blocked:
        project(unsafe, budget=Budget(bytes=project(unsafe).usage.bytes-1))
    assert blocked.value.protected == ((0, (0, 3000), 1),)


def test_new_text_uses_supplied_boundaries_only_and_preserves_source_order():
    earlier = window("z", "F"*1000, incoming="NEW", segment_ends=(250, 500))
    later = window("a", "网"*500, incoming="NEW", segment_ends=(300, 900, 1100))
    full = project(earlier, later)
    plan = project(earlier, later, budget=Budget(bytes=full.usage.bytes-1))
    assert plan.rows[0]["granularity"] == "FULL"
    [step] = plan.changes
    assert step["slot"] == 1 and step["reason"] == "PARTIAL"
    assert plan.rows[1]["archive"] == (0, 1500)
    assert plan.rows[1]["omitted"] == [(900, 1500)]
    assert plan.audit[1]["projected"] == ((0, 900),)
    assert plan.audit[1]["first"] is None
    with pytest.raises(ContextCapacityExceeded):
        project(earlier, later, budget=Budget(bytes=1))


def test_scope_revocation_stale_versions_and_receipt_integrity_fail_closed():
    raw = window("restricted-id", "secret material", incoming="RESTORED")
    expired = replace(raw, receipt=replace(raw.receipt, epoch_match="MISMATCH"))
    for plan in (project(raw, authorize=lambda _: None), project(expired),
                 project(raw, scope=("case", "other", "request:1")),
                 project(raw, scope=("case", SCOPE[1], "request:2"))):
        assert plan.rows == ({"status": "EXCLUDED"},)
        assert b"secret material" not in plan.request and b"restricted-id" not in plan.request
    historical = project(expired, authorize=lambda _: "HISTORICAL")
    assert historical.rows[0]["applicability"] == "HISTORICAL"
    assert historical.rows[0]["parts"][0]["text"] == raw.text
    with pytest.raises(ValueError, match="receipt"):
        project(replace(raw, text="wrong bytes"))


def test_stale_references_and_revocations_never_repopulate_an_empty_baseline():
    w = window("a", "Private bytes")
    receipt = delivery(w)
    withdrawn = project(w, previous=[receipt], authorize=lambda _: None)
    assert not withdrawn.audit and withdrawn.rows == ({"status": "EXCLUDED"},)
    folded = replace(receipt, resident=False)
    assert "parts" not in project(w, previous=[folded]).rows[0]
    restored = project(replace(w, incoming="RESTORED"), previous=[folded])
    assert restored.audit[0]["first"] == 1 and restored.audit[0]["tier"] == 0
    assert "parts" not in project(w, previous=[replace(
        receipt, scope=("case", SCOPE[1], "another-request"),
    )]).rows[0]
    other_epoch = window("a", "Private bytes", epoch="epoch2")
    assert "parts" not in project(other_epoch, previous=[receipt]).rows[0]
    assert not project(w, previous=[receipt], authorize=lambda _: "HISTORICAL").audit


def test_current_incoming_order_not_older_display_position_controls_segmentation():
    old = window("old", "O"*1000)
    first = window("new", "N"*1000, incoming="NEW", segment_ends=(500,))
    second = replace(old, incoming="RESTORED", segment_ends=(500,))
    full = project(old, first, second)
    plan = project(old, first, second, budget=Budget(bytes=full.usage.bytes-1))
    assert plan.rows[1]["granularity"] == "FULL"
    assert plan.rows[0]["omitted"] == plan.rows[2]["omitted"] == [(500, 1000)]
    assert b"O" * 500 in plan.request and plan.request.count(b"O" * 500) == 1
    assert plan.audit[0]["first"] == 1


def test_conflicting_overlap_or_residency_never_silently_selects_a_winner():
    first = window("a", "0123456789", 0, 6)
    second = window("a", "0123456789", 3, 10)
    forged = replace(second, text="ABC6789", receipt=replace(
        second.receipt, slice_digest=sha256(b"ABC6789").hexdigest(),
    ))
    with pytest.raises(ValueError, match="Conflicting bytes"):
        project(first, forged)
    with pytest.raises(ValueError, match="Conflicting prior residency"):
        project(first, previous=[delivery(first), delivery(first, resident=False)])
