"""Synthetic transport allowance and denial fixtures; no network or curated cases."""

import json

import pytest

from anthill.knowledge.paper_kb.delivery import GUIDANCE_FIELD, PaperPlan
from scripts.ctbench_eval.guidance import require_reviewed
from scripts.ctbench_eval.wire import Rejected, SendGate

_ENDPOINT = "https://api.deepseek.com/v1/chat/completions"


def plan(notes=("Compare synthetic sensor outputs.",), fragments=frozenset()):
    return PaperPlan("fulltext", "0" * 64, "1" * 64, (), (), notes, fragments)


def packet(text):
    return {
        "model": "deepseek-flash",
        "messages": [
            {"role": "system", "content": "# General Diagnosis Agent\nSynthesized test"},
            {"role": "user", "content": json.dumps(text)},
        ],
        "max_tokens": 6000,
        "thinking": {"type": "disabled"},
        "temperature": 0,
    }


def current(payload):
    return dict(
        final_turn=False, execution_phase="INVESTIGATION", context_pack={GUIDANCE_FIELD: payload}
    )


def test_exact_plan_counts_only_if_actually_present():
    approved = plan()
    check = require_reviewed(approved)
    assert check(packet(current(approved.payload))) == list(approved.note_hashes)
    assert check(packet(dict(context_pack={}))) == []
    rec = []
    gate = SendGate(rec.append, "dummy", check)
    assert (
        gate.check("POST", _ENDPOINT, json.dumps(packet(current(approved.payload))).encode()) == 1
    )
    assert rec[-1]["guidance"] == list(approved.note_hashes)


def test_reject_terminal_wrong_role_hidden_copies_and_no_note_plan():
    approved = plan()
    for content in (
        dict(current(approved.payload), final_turn=True),
        dict(current(approved.payload), execution_phase="TERMINAL_ONLY"),
        dict(current(approved.payload), extra=approved.notes[0]),
        dict(current(approved.payload), moved={GUIDANCE_FIELD: approved.payload}),
        dict(current(approved.payload), passage_id=1),
        current({"boundary": approved.payload["boundary"], "notes": ["changed note"]}),
    ):
        with pytest.raises(Rejected):
            require_reviewed(approved)(packet(content))
    body = packet(current(approved.payload))
    body["messages"][0]["content"] = "# Scoping Agent"
    with pytest.raises(Rejected):
        require_reviewed(approved)(body)
    body = packet(current(approved.payload))
    body["messages"].append({"role": "user", "content": json.dumps({"later": True})})
    with pytest.raises(Rejected):
        require_reviewed(approved)(body)
    with pytest.raises(Rejected):
        require_reviewed(plan(notes=()))(packet(current(approved.payload)))


def test_off_mode_and_source_fragment_fail_closed():
    approved = plan(fragments=frozenset({"dummy local source contains a protected full passage"}))
    with pytest.raises(Rejected, match="MATCHED_SOURCE_FRAGMENT"):
        require_reviewed(approved)(
            packet({"text": "Dummy local source contains a protected full passage."})
        )
    with pytest.raises(Rejected, match="DATA_BOUNDARY"):
        SendGate(lambda _: None, "dummy").check(
            "POST",
            _ENDPOINT,
            json.dumps(packet(current(approved.payload))).encode(),
        )
