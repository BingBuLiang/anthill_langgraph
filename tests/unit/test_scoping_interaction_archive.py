"""Private Initial Scoping fact records: no public body or duplicate device archive."""
import json
import stat
from hashlib import sha256

import pytest

from anthill.infrastructure.agent_backends import model_debug
from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive


def assistant(arguments='{ "mode": "FIND_ADDRESS", "address": "example" }', **extra):
    return {"role": "assistant", "content": "Inspect the reported address.", "tool_calls": [
        {"id": "c0:one", "type": "function", "function": {"name": "explore", "arguments": arguments}},
    ], **extra}


def outcome(**fields):
    return {"role": "tool", "tool_call_id": "c0:one",
            "content": json.dumps({"status": "EXECUTED", **fields}, ensure_ascii=False)}


def test_private_original_order_format_and_reference_are_not_a_delivery_receipt(tmp_path):
    root = tmp_path / "archive"
    sink = LocalModelDebugArchive(root, "case/c0", None)
    binding = {"delegation_id": "d1", "invocation": "d1:4"}
    proposals = assistant()
    result = outcome(feedback={"status":"REUSED_QUERY","nodes":[]})
    examples = [
        ("assistant_received", proposals), ("tool_outcome", result),
        ("tools_sent", {"messages": [result]}),
    ]
    for index, (kind, payload) in enumerate(examples, start=1):
        meta = sink.write_scoping_interaction(kind, binding, payload)
        assert set(meta) == {"ref", "record_sha256", "status"} and meta["status"] == "SAVED"
        path = root / meta["ref"]
        assert path.name == f"{index:04d}.json"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        for directory in (root, path.parent, path.parent.parent):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        raw = path.read_bytes()
        record = json.loads(raw)
        assert sha256(raw).hexdigest() == meta["record_sha256"]
        assert record == {"kind": kind, "binding": binding, "payload": payload}


@pytest.mark.parametrize(("kind", "payload"), [
    ("assistant_received", assistant(reasoning_content="not public")),
    ("assistant_received", assistant('{"psw":{"p\\u0061ssword":"forbidden"}}')),
    ("assistant_received", assistant('{"Bearer obvious-private-token-material":"value"}')),
    ("tool_outcome", outcome(item={"stream":"stdout", "text":"raw archive line"})),
    ("tool_outcome", outcome(evidence_access_feedback={"windows":[{"text":"private device stdout"}]})),
    ("tools_sent", {"messages":[outcome(stdout="a raw capture")]}),
    ("tools_sent", {"messages":[outcome(evidence_access_feedback={"windows":[{"stream":"stdout"}]})]}),
])
def test_sensitive_fact_is_omitted_entirely(kind, payload, tmp_path):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", "fixture-only-api-key")
    assert sink.write_scoping_interaction(kind, {}, payload) == {"status":"SENSITIVE_CONTENT"}
    assert not root.exists()


def test_unknown_content_and_capacity_are_not_recorded(tmp_path, monkeypatch):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", None)
    assert sink.write_scoping_interaction("new", {}, {}) == {"status":"UNSAFE_KIND"}
    assert sink.write_scoping_interaction("assistant_received", {}, assistant(audio={"data":"xxx"})) == {
        "status":"UNSAFE_ENVELOPE"}
    assert sink.write_scoping_interaction("assistant_received", {}, assistant("x"*65537)) == {
        "status":"RECORD_LIMIT"}
    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", 30)
    assert sink.write_scoping_interaction("tool_outcome", {}, outcome()) == {"status":"RECORD_LIMIT"}
    assert not root.exists()


def test_scoping_archive_refuses_unsafe_directory_and_run_overflow(tmp_path, monkeypatch):
    root = tmp_path / "debug"
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    sink = LocalModelDebugArchive(root, "case/c0", None)
    assert sink.write_scoping_interaction("tool_outcome", {}, outcome()) == {"status":"UNAVAILABLE"}
    assert list(root.iterdir()) == []
    root.chmod(0o700)
    meta = sink.write_scoping_interaction("tool_outcome", {}, outcome())
    size = (root / meta["ref"]).stat().st_size
    monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", size + 1)
    assert sink.write_scoping_interaction("tool_outcome", {}, outcome()) == {"status":"RUN_LIMIT"}
    assert len(list(root.rglob("*.json"))) == 1


@pytest.mark.parametrize(("cut", "expected"), [("R4-C-1", 15), ("R6-C-1", 25)])
def test_frozen_native_messages_preserve_public_content_within_existing_archive_limits(tmp_path, cut, expected):
    """Archive capability only; fixture responses are not new business actions or receipts."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / ".anthill" / "ctbench" /
              "scoping-history-tools-3x2" / cut / "request.json")
    if not source.is_file():
        pytest.skip("Frozen Q37 experimental request is unavailable")
    root = tmp_path / "archive"
    sink = LocalModelDebugArchive(root, "case/c0", None)
    batch = []
    round_number = 0
    written = 0

    def check(kind, message):
        nonlocal written
        ref = sink.write_scoping_interaction(kind, {"invocation": f"archive:{round_number}"}, message)
        assert ref["status"] == "SAVED"
        assert json.loads((root / ref["ref"]).read_bytes())["payload"] == message
        written += 1

    for msg in json.loads(source.read_bytes())["messages"]:
        if msg["role"] == "assistant":
            if batch:
                check("tools_sent", {"messages": batch})
            batch = []
            round_number += 1
            check("assistant_received", msg)
        elif msg["role"] == "tool":
            check("tool_outcome", msg)
            batch.append(msg)
    if batch:
        check("tools_sent", {"messages": batch})
    assert written == expected


@pytest.mark.parametrize("arguments", [
    '{"address": "example",}', '{"address": "first", "address": "second"}',
    '{"limit": NaN}', '{"limit": 1e999}',
])
def test_malformed_arguments_omit_original_without_claiming_secret(arguments, tmp_path):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", None)
    assert sink.write_scoping_interaction("assistant_received", {}, assistant(arguments)) == {
        "status": "UNSAFE_ARGUMENT_ENCODING",
    }
    assert not root.exists()


@pytest.mark.parametrize("message", [
    assistant('{"p\\u0061ssword": "labeled-secret",}'),
    assistant('{"mode": "FIND_ADDRESS",}', refusal="Bearer obviously-confidential-token"),
])
def test_malformed_arguments_do_not_override_sensitive_status(message, tmp_path):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", None)
    assert sink.write_scoping_interaction("assistant_received", {}, message) == {
        "status": "SENSITIVE_CONTENT",
    }
    assert not root.exists()

@pytest.mark.parametrize("content", [
    "Bearer obviously-confidential-token", "Never save fixture-only-api-key.",
    "-----BEGIN PRIVATE KEY-----", "z" * (model_debug.MAX_RECORD_BYTES + 1), "\ud800",
])
def test_only_unstorable_public_content_is_omitted_with_core_intact(content, tmp_path):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", "fixture-only-api-key")
    original = assistant(content=content)
    meta = sink.write_scoping_interaction("assistant_received", {"invocation": "d1:4"}, original)
    assert meta["status"] == "SAVED_WITH_OMISSION" and meta["omitted_fields"] == ["content"]
    raw = (root / meta["ref"]).read_bytes()
    assert sha256(raw).hexdigest() == meta["record_sha256"]
    saved = json.loads(raw)
    assert saved["omitted_fields"] == ["content"]
    assert saved["payload"] == {key: value for key, value in original.items() if key != "content"}
    assert original["content"] == content and content.encode(errors="surrogatepass") not in raw


def test_unstorable_core_prevents_even_partial_record(tmp_path):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", None)
    original = assistant('{"password": "required-but-unsafe"}', content="Bearer optional-confidential-token")
    assert sink.write_scoping_interaction("assistant_received", {}, original) == {
        "status": "SENSITIVE_CONTENT",
    }
    assert not root.exists()

def test_optional_content_that_would_exhaust_run_space_is_omitted(tmp_path, monkeypatch):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", None)
    monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", 400)
    original = assistant(content="otherwise safe verbose prose" * 15)
    meta = sink.write_scoping_interaction("assistant_received", {}, original)
    assert meta["status"] == "SAVED_WITH_OMISSION"
    saved = json.loads((root / meta["ref"]).read_bytes())
    assert saved["payload"]["tool_calls"] == original["tool_calls"]


def test_scoping_fixed_64_record_boundary_does_not_change_verifier_default(tmp_path):
    root = tmp_path / "debug"
    scoping = LocalModelDebugArchive(root, "case/c0", None, max_records=64)
    verifier = LocalModelDebugArchive(root, "case/c0", None)

    def verify():
        return verifier.write_call({}, "system", b"{}", '{"type":"object"}', None, ())

    for index in range(1, 65):
        meta = scoping.write_scoping_interaction("tool_outcome", {"sequence": index}, outcome())
        assert meta["status"] == "SAVED" and meta["ref"].endswith(f"/{index:04d}.json")
    scoping_dir = (root / meta["ref"]).parent
    assert scoping.write_scoping_interaction("tool_outcome", {}, outcome()) == {"status": "RUN_LIMIT"}
    assert len(list(scoping_dir.iterdir())) == 64
    assert not (scoping_dir / "0065.json").exists()

    for index in range(1, 33):
        meta = verify()
        assert meta["status"] == "SAVED" and meta["ref"].endswith(f"/{index:04d}.json")
    verifier_dir = (root / meta["ref"]).parent
    assert verify() == {"status":"RUN_LIMIT"}
    assert len(list(verifier_dir.iterdir())) == 32
    assert not (verifier_dir / "0033.json").exists()


@pytest.mark.parametrize("invalid", [0, -1, True, 1.0])
def test_private_archive_requires_a_positive_integer_record_limit(tmp_path, invalid):
    with pytest.raises(ValueError, match="positive integer"):
        LocalModelDebugArchive(tmp_path / "debug", "case/c0", None, max_records=invalid)


def test_research_archive_unbounded_slots_does_not_bypass_byte_guard(tmp_path, monkeypatch):
    root = tmp_path / "research"
    sink = LocalModelDebugArchive(root, "case:c0", None, max_records=None)
    assert sink.scoping_interaction_room() == (None, model_debug.MAX_RUN_BYTES)
    result = sink.write_scoping_interaction("tool_outcome", {}, outcome())
    size = (root / result["ref"]).stat().st_size
    monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", size + 1)
    assert sink.scoping_interaction_room() == (None, 1)
    assert sink.write_scoping_interaction("tool_outcome", {}, outcome()) == {"status": "RUN_LIMIT"}


def test_larger_fixed_count_does_not_relax_record_or_run_byte_limit(tmp_path, monkeypatch):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", None, max_records=64)
    song = outcome(comment="bounded ordinary tool feedback")
    meta = sink.write_scoping_interaction("tool_outcome", {}, song)
    path = root / meta["ref"]
    size = path.stat().st_size

    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", size - 1)
    assert sink.write_scoping_interaction("tool_outcome", {}, song) == {"status": "RECORD_LIMIT"}
    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", size)
    monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", 2 * size)
    assert sink.write_scoping_interaction("tool_outcome", {}, song)["status"] == "SAVED"
    assert sink.write_scoping_interaction("tool_outcome", {}, song) == {"status": "RUN_LIMIT"}
    assert len(list(path.parent.iterdir())) == 2


def test_real_byte_ceilings_hold_before_scoping_count_limit(tmp_path):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case/c0", None, max_records=64)
    kind = "tool_outcome"
    binding = {}
    overhead = len(json.dumps(
        {"kind": kind, "binding": binding, "payload": outcome(comment="")},
        ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode())
    record_limit = 256 * 1024
    run_limit = 2 * 1024 * 1024
    assert model_debug.MAX_RECORD_BYTES == record_limit
    assert model_debug.MAX_RUN_BYTES == run_limit
    exact = outcome(comment="x" * (record_limit - overhead))
    oversized = outcome(comment="x" * (record_limit - overhead + 1))
    assert sink.write_scoping_interaction(kind, binding, oversized) == {"status": "RECORD_LIMIT"}
    for sequence in range(1, 9):
        saved = sink.write_scoping_interaction(kind, binding, exact)
        assert saved["status"] == "SAVED" and saved["ref"].endswith(f"/{sequence:04d}.json")
        assert (root / saved["ref"]).stat().st_size == record_limit
    assert sink.write_scoping_interaction(kind, binding, outcome()) == {"status": "RUN_LIMIT"}
    assert len(list((root / saved["ref"]).parent.glob("*.json"))) == 8
