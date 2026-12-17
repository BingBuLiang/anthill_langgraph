"""No network or real question data required."""

import json

import pytest

from scripts.ctbench_eval.receipts import MODES, QUESTIONS, create, reserve
from scripts.ctbench_eval.wire import Rejected, SendGate, validate_packet

_URL = "https://api.deepseek.com/v1/chat/completions"


def packet(**change):
    body = {
        "model": "deepseek-flash",
        "messages": [{"role": "user", "content": "Compare sampled counters."}],
        "thinking": {"type": "disabled"},
        "max_tokens": 6000,
        "temperature": 0,
    }
    body.update(change)
    return json.dumps(body).encode()


def test_accept_approved_wire_shape():
    assert validate_packet("POST", _URL, packet())["temperature"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"temperature": True},
        {"max_tokens": 6001},
        {"model": "not-approved"},
        {"thinking": {"type": "enabled"}},
        {"stream": True},
        {"messages": [{"role": "system", "content": [{"type": "image"}]}]},
        {
            "messages": [
                {"role": "tool", "content": json.dumps({"stdout": "sample"}), "tool_call_id": "x"}
            ]
        },
        {"messages": [{"role": "user", "content": json.dumps({"standard-answer": "x"})}]},
        {"messages": [{"role": "user", "content": json.dumps({"research_notes": ["unreviewed"]})}]},
        {"messages": [{"role": "user", "content": "%PDF-1.7\nsample"}]},
    ],
)
def test_reject_unapproved_wire_shape(changes):
    with pytest.raises(Rejected):
        validate_packet("POST", _URL, packet(**changes))


@pytest.mark.parametrize(
    "url",
    [
        "https://api.deepseek.com.example/v1/chat/completions",
        "https://extra@api.deepseek.com/chat/completions",
        "http://api.deepseek.com/chat/completions",
        "https://api.deepseek.com/v1/chat/completions?unauthorized=1",
    ],
)
def test_reject_other_target(url):
    with pytest.raises(Rejected, match="ENDPOINT"):
        validate_packet("POST", url, packet())


def test_transport_fail_closed_and_duplicate():
    receipts = []
    gate = SendGate(receipts.append, "test-key")
    assert gate.check("POST", _URL, packet()) == 1
    gate.outcome(1, status=200)
    with pytest.raises(Rejected, match="DUPLICATE"):
        gate.check("POST", _URL, packet())
    assert gate.used == 1 and gate.halted
    gate = SendGate(receipts.append, "test-key")
    assert gate.check("POST", _URL, packet()) == 1
    gate.outcome(1, status=308)
    with pytest.raises(Rejected, match="STOPPED"):
        gate.check("POST", _URL, packet())


def test_wire_budget_and_credential_scan():
    gate = SendGate(lambda _: None, "test-key")
    with pytest.raises(Rejected, match="DATA_BOUNDARY"):
        gate.check("POST", _URL, packet(messages=[{"role": "user", "content": "test-key"}]))
    gate = SendGate(lambda _: None, "")
    for i in range(40):
        raw = packet(messages=[{"role": "user", "content": f"Synthetic sample {i}"}])
        assert gate.check("POST", _URL, raw) == i + 1
    with pytest.raises(Rejected, match="REQUEST_LIMIT"):
        gate.check("POST", _URL, packet())


def test_aggregate_budget_via_exclusive_phase_slots(tmp_path):
    with pytest.raises(ValueError, match="phase one"):
        reserve(tmp_path, "batch2", "card", QUESTIONS[0])
    for q in QUESTIONS:
        d = reserve(tmp_path, "batch1", "off", q)
        create(d / "ended.json", {"status": "STOPPED"})
        with pytest.raises(FileExistsError):
            reserve(tmp_path, "batch1", "off", q)
    for mode in MODES["batch2"]:
        for q in QUESTIONS:
            reserve(tmp_path, "batch2", mode, q)
    assert len(list(tmp_path.iterdir())) == 6
    with pytest.raises(ValueError, match="unapproved"):
        reserve(tmp_path, "batch2", "off", QUESTIONS[0])
