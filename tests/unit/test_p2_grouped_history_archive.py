"""P2 grouping protects actual append-only facts and leaves the C0 writer separate."""

import json
import os
import stat
from hashlib import sha256
from pathlib import Path

import pytest

from anthill.infrastructure.agent_backends import model_debug
from anthill.infrastructure.agent_backends.model_debug import (
    LocalGroupedInteractionArchive,
    read_grouped_interaction_frame,
)

CASE = "case:fixture"
ACTOR = "diagnosis.general:fixture"
ROLE = "diagnosis.general"


def make(root, actor=ACTOR, *, case=CASE):
    return LocalGroupedInteractionArchive(root, case, actor, "fixture-api-key", role=ROLE)


def proposal(
    call_id="fixture-call",
    *,
    content="Public candidate remains unsettled.",
    args='{ "scope" : "local" }',
):
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "look", "arguments": args}}
        ],
    }


def tool(call_id="fixture-call", status="REUSED", **detail):
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": json.dumps({"status": status, **detail}, ensure_ascii=False),
    }


def append(archive, kind, payload, *, invocation="r1", **binding):
    return archive.append(kind, {"invocation": invocation, **binding}, payload)


def verified_frame(root, result):
    assert result["status"] in {"SAVED", "SAVED_WITH_OMISSION"}
    ref = Path(result["ref"])
    assert not ref.is_absolute()
    path = root / ref
    data = path.read_bytes()
    first = result["record_offset"]
    exact = data[first : first + result["record_bytes"]]
    assert len(exact) == result["record_bytes"] and exact.endswith(b"\n")
    assert sha256(exact).hexdigest() == result["record_sha256"]
    return path, exact, json.loads(exact)


def test_per_producing_invocation_append_preserves_raw_args_and_all_facts(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    assistant = proposal()
    assert append(archive, "tool_outcome", tool()) == {"status": "UNSAFE_BINDING"}
    received = append(archive, "assistant_received", assistant)
    path, prefix, first = verified_frame(root, received)
    assert first == {
        "kind": "assistant_received",
        "binding": {"invocation": "r1", "case_id": CASE, "actor": ACTOR, "role": ROLE},
        "payload": assistant,
        "arrival_index": 0,
        "prefix_sha256": sha256(b"").hexdigest(),
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert all(
        stat.S_IMODE(item.stat().st_mode) == 0o700
        for item in (root, path.parent, path.parent.parent)
    )

    # Order here is actual append order. A retry is prior attempted disclosure,
    # never a new execution or evidence Receipt.
    outcome = tool(status="REUSED", actual_ref="obs:fixture")
    written = append(archive, "tool_outcome", outcome)
    _, result_bytes, result = verified_frame(root, written)
    sent = append(archive, "tools_sent", {"messages": [outcome]}, sent_invocation="r2:attempt1")
    _, sent_bytes, sent_frame = verified_frame(root, sent)
    retry = append(archive, "tools_sent", {"messages": [outcome]}, sent_invocation="r2:attempt2")
    _, retry_bytes, _ = verified_frame(root, retry)
    assert result["payload"] == outcome
    assert result["binding"]["submission_index"] == 0
    assert result["arrival_index"] == 1
    assert result["prefix_sha256"] == sha256(prefix).hexdigest()
    assert (
        read_grouped_interaction_frame(
            root,
            CASE,
            ACTOR,
            role=ROLE,
            record_ref=written,
        )
        == result
    )
    assert sent_frame["binding"]["invocation"] == "r1"
    assert sent_frame["binding"]["sent_invocation"] == "r2:attempt1"
    assert all(item["ref"] == received["ref"] for item in (written, sent, retry))
    assert written["record_offset"] == len(prefix)
    assert path.read_bytes() == prefix + result_bytes + sent_bytes + retry_bytes
    assert verified_frame(root, received)[1] == prefix

    # A provider can legally reuse a tool call ID in a different invocation.
    next_turn = append(archive, "assistant_received", assistant, invocation="r2")
    assert next_turn["ref"] != received["ref"] and next_turn["record_offset"] == 0
    assert append(archive, "tool_outcome", outcome) == {"status": "UNSAFE_BINDING"}
    assert append(archive, "assistant_received", assistant) == {"status": "UNSAFE_BINDING"}


def test_numerical_limits_are_32_groups_not_32_events(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    for turn in range(1, 33):
        invocation = f"r{turn}"
        assert (
            append(archive, "assistant_received", proposal(), invocation=invocation)["status"]
            == "SAVED"
        )
        assert append(archive, "tool_outcome", tool(), invocation=invocation)["status"] == "SAVED"
    assert archive.room()[0] == 0
    assert (
        append(
            archive,
            "tools_sent",
            {"messages": [tool()]},
            invocation="r32",
            sent_invocation="r33:dispatch",
        )["status"]
        == "SAVED"
    )
    assert append(archive, "assistant_received", proposal(), invocation="r33") == {
        "status": "RUN_LIMIT"
    }
    assert len(list(root.rglob("*.jsonl"))) == 32


def test_actor_case_and_old_format_are_disjoint(tmp_path):
    root = tmp_path / "debug"
    general = make(root)
    actor = "assignment:other"
    sibling = make(root, actor)
    other_case = make(root, case="case:other")
    first = append(general, "assistant_received", proposal())
    assert append(general, "tool_outcome", tool(), actor=actor) == {"status": "UNSAFE_BINDING"}
    assert append(sibling, "tool_outcome", tool(), actor=ACTOR) == {"status": "UNSAFE_BINDING"}
    assert append(general, "tool_outcome", tool(), case_id="case:other") == {
        "status": "UNSAFE_BINDING"
    }
    second = append(sibling, "assistant_received", proposal())
    third = append(other_case, "assistant_received", proposal())
    assert Path(first["ref"]).parent.parent == Path(second["ref"]).parent.parent
    assert Path(first["ref"]).parent != Path(second["ref"]).parent
    assert Path(first["ref"]).parent.parent != Path(third["ref"]).parent.parent
    legacy = model_debug.LocalModelDebugArchive(root, CASE, None)
    legacy_record = legacy.write_scoping_interaction("assistant_received", {}, proposal())
    assert set(legacy_record) == {"status", "ref", "record_sha256"}
    old_path = root / legacy_record["ref"]
    assert old_path.suffix == ".json" and not old_path.read_bytes().endswith(b"\n")
    assert json.loads(old_path.read_bytes())["payload"] == proposal()


def test_group_byte_cap_is_cumulative_and_run_byte_cap_is_independent(tmp_path, monkeypatch):
    root = tmp_path / "debug"
    archive = make(root)
    assistant = proposal(content="")
    assistant["tool_calls"].extend(proposal("second-provider-call")["tool_calls"])
    first = append(archive, "assistant_received", assistant)
    path, prefix, _ = verified_frame(root, first)
    outcome = append(archive, "tool_outcome", tool(status="FAILED"))
    assert outcome["status"] == "SAVED"
    saved = path.read_bytes()
    # Both individual fact frames fit, but their sum in this file does not.
    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", len(saved) + 1)
    assert append(archive, "tool_outcome", tool("second-provider-call")) == {
        "status": "RECORD_LIMIT"
    }
    assert path.read_bytes() == saved and saved.startswith(prefix)

    monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", len(saved) + 1)
    body = proposal()
    body.pop("content")
    assert append(archive, "assistant_received", body, invocation="r2") == {"status": "RUN_LIMIT"}
    assert tuple(root.rglob("*.jsonl")) == (path,)


def test_grouped_storage_does_not_drop_safe_prose_to_fit_resources(tmp_path, monkeypatch):
    root = tmp_path / "debug"
    archive = make(root)
    response = proposal(content="Safe public account " * 1024)
    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", 8192)
    assert append(archive, "assistant_received", response) == {"status": "RECORD_LIMIT"}
    assert not list(root.rglob("*.jsonl"))
    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", 65536)
    monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", 8192)
    assert append(archive, "assistant_received", response) == {"status": "RUN_LIMIT"}
    assert not list(root.rglob("*.jsonl"))


def test_sensitive_prose_omission_leaves_core_and_sensitive_arguments_do_not_write(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    body = proposal(content="Bearer fixture-api-key")
    omitted = append(archive, "assistant_received", body)
    _, exact, record = verified_frame(root, omitted)
    assert omitted["status"] == "SAVED_WITH_OMISSION"
    assert omitted["omitted_fields"] == record["omitted_fields"] == ["content"]
    assert record["payload"]["tool_calls"] == body["tool_calls"]
    assert b"fixture-api-key" not in exact
    unsafe = proposal(args='{"password":"do not persist"}')
    assert append(archive, "assistant_received", unsafe, invocation="r2") == {
        "status": "SENSITIVE_CONTENT"
    }
    oversized = proposal(args='{"note":"' + ("x" * 65536) + '"}')
    assert append(archive, "assistant_received", oversized, invocation="r2") == {
        "status": "RECORD_LIMIT"
    }
    assert len(list(root.rglob("*.jsonl"))) == 1


def test_same_size_tamper_never_appends_to_unverified_prefix(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    first = append(archive, "assistant_received", proposal())
    path, prefix, _ = verified_frame(root, first)
    tampered = prefix.replace(b"local", b"other", 1)
    assert len(tampered) == len(prefix) and tampered != prefix
    path.write_bytes(tampered)
    assert append(archive, "tool_outcome", tool()) == {"status": "UNAVAILABLE"}
    assert path.read_bytes() == tampered
    assert archive.room() == (0, 0)
    assert append(archive, "assistant_received", proposal(), invocation="r2") == {
        "status": "UNAVAILABLE"
    }


def test_short_append_preserves_acknowledged_prefix_and_emits_no_index(tmp_path, monkeypatch):
    root = tmp_path / "debug"
    archive = make(root)
    first = append(archive, "assistant_received", proposal())
    path, prefix, _ = verified_frame(root, first)
    write = os.write
    with monkeypatch.context() as patch:
        patch.setattr(model_debug.os, "write", lambda fd, data: write(fd, data[:10]))
        assert append(archive, "tool_outcome", tool()) == {"status": "UNAVAILABLE"}
    assert path.read_bytes()[: len(prefix)] == prefix
    assert verified_frame(root, first)[1] == prefix
    assert read_grouped_interaction_frame(root, CASE, ACTOR, role=ROLE, record_ref=first)[
        "kind"
    ] == ("assistant_received")
    assert archive.room() == (0, 0)
    assert append(archive, "tool_outcome", tool()) == {"status": "UNAVAILABLE"}


def test_group_rejects_unsafe_file_mode_even_with_known_good_bytes(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    first = append(archive, "assistant_received", proposal())
    path, prefix, _ = verified_frame(root, first)
    path.chmod(0o640)
    assert append(archive, "tool_outcome", tool()) == {"status": "UNAVAILABLE"}
    assert path.read_bytes() == prefix


def test_wrong_duplicate_and_prearrival_tool_outcomes_never_append(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    mixed = proposal("provider-first")
    mixed["tool_calls"].extend(proposal("provider-second")["tool_calls"])
    first = append(archive, "assistant_received", mixed)
    path, prefix, _ = verified_frame(root, first)
    sent = {"messages": [tool("provider-first"), tool("provider-second")]}
    assert append(archive, "tools_sent", sent, sent_invocation="r2") == {"status": "UNSAFE_BINDING"}
    assert append(archive, "tool_outcome", tool("unproposed")) == {"status": "UNSAFE_BINDING"}
    assert append(archive, "tool_outcome", tool("provider-second"), submission_index=0) == {
        "status": "UNSAFE_BINDING",
    }
    assert append(
        archive, "tool_outcome", tool("provider-first"), tool_call_id="provider-second"
    ) == {
        "status": "UNSAFE_BINDING",
    }
    assert path.read_bytes() == prefix

    earlier = append(archive, "tool_outcome", tool("provider-second"))
    later = append(archive, "tool_outcome", tool("provider-first"))
    assert earlier["record_offset"] < later["record_offset"]
    assert verified_frame(root, earlier)[2]["binding"]["submission_index"] == 1
    assert verified_frame(root, later)[2]["binding"]["submission_index"] == 0
    assert append(archive, "tool_outcome", tool("provider-first")) == {"status": "UNSAFE_BINDING"}
    assert append(archive, "tools_sent", sent) == {"status": "UNSAFE_BINDING"}
    for messages in (sent["messages"][::-1], sent["messages"][:1]):
        assert append(archive, "tools_sent", {"messages": messages}, sent_invocation="r2") == {
            "status": "UNSAFE_BINDING",
        }
    assert append(archive, "tools_sent", sent, sent_invocation="r2")["status"] == "SAVED"
    assert append(archive, "tools_sent", sent, sent_invocation="r2") == {"status": "UNSAFE_BINDING"}


def test_preserves_actual_duplicate_id_proposal_but_rejects_ambiguous_id_outcome(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    malformed = proposal()
    malformed["tool_calls"].extend(proposal()["tool_calls"])
    received = append(archive, "assistant_received", malformed)
    assert verified_frame(root, received)[2]["payload"] == malformed
    assert append(archive, "tool_outcome", tool()) == {"status": "UNSAFE_BINDING"}


def test_independent_read_rejects_cross_actor_invalid_pointer_and_corrupt_prefix(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    first = append(archive, "assistant_received", proposal())
    result = append(archive, "tool_outcome", tool())
    path, record, _ = verified_frame(root, result)

    for override in ({"case_id": "case:unrelated"}, {"actor": "unrelated"}, {"role": "other"}):
        binding = {"case_id": CASE, "actor": ACTOR, "role": ROLE, **override}
        with pytest.raises(ValueError, match="index|identity"):
            read_grouped_interaction_frame(root, **binding, record_ref=result)
    for override in ({"record_offset": 2}, {"record_bytes": 3}, {"ref": "../../etc/passwd"}):
        with pytest.raises(ValueError):
            read_grouped_interaction_frame(
                root, CASE, ACTOR, role=ROLE, record_ref={**result, **override}
            )
    original = path.read_bytes()
    mutated = original.replace(b"local", b"other", 1)
    assert len(mutated) == len(original) and mutated != original
    assert mutated[result["record_offset"] :] == record  # later indexed frame itself is unchanged
    path.write_bytes(mutated)
    with pytest.raises(ValueError, match="frame does not match index"):
        read_grouped_interaction_frame(root, CASE, ACTOR, role=ROLE, record_ref=first)
    with pytest.raises(ValueError, match="prefix differs"):
        read_grouped_interaction_frame(root, CASE, ACTOR, role=ROLE, record_ref=result)


@pytest.mark.parametrize("bad", ['{"scope":"local",}', '{"scope":"one","scope":"two"}'])
def test_inspectable_malformed_arguments_are_archived_as_received_not_rewritten(tmp_path, bad):
    root = tmp_path / "debug"
    archive = make(root)
    original = proposal(args=bad)
    meta = append(archive, "assistant_received", original)
    assert meta["status"] == "SAVED"
    saved = read_grouped_interaction_frame(root, CASE, ACTOR, role=ROLE, record_ref=meta)
    assert saved["payload"] == original
    assert (
        append(archive, "tool_outcome", tool(status="REJECTED", code="INVALID_TOOL_ARGUMENTS"))[
            "status"
        ]
        == "SAVED"
    )
    old = model_debug.LocalModelDebugArchive(root, CASE, None)
    assert old.write_scoping_interaction("assistant_received", {}, original) == {
        "status": "UNSAFE_ARGUMENT_ENCODING",
    }


@pytest.mark.parametrize(
    ("bad", "status"),
    [
        ('{"scope":"unclosed', "UNSAFE_ARGUMENT_ENCODING"),
        ('{"scope":NaN}', "UNSAFE_ARGUMENT_ENCODING"),
        ('{"scope":"x","p\u0061ssword":"not storable",}', "SENSITIVE_CONTENT"),
        ('{"a":{"p\u0061ssword":"must not save"},"a":"safe-last"}', "SENSITIVE_CONTENT"),
    ],
)
def test_group_still_refuses_uninspectable_or_sensitive_arguments(tmp_path, bad, status):
    root = tmp_path / "debug"
    archive = make(root)
    assert append(archive, "assistant_received", proposal(args=bad)) == {"status": status}
    assert not root.exists()


@pytest.mark.parametrize("args", ["[]", "null", '"ordinary scalar"'])
def test_grouped_keeps_complete_inspectable_nonobject_json_as_a_protocol_fact(tmp_path, args):
    root = tmp_path / "debug"
    archive = make(root)
    original = proposal(args=args)
    ref = append(archive, "assistant_received", original)
    assert ref["status"] == "SAVED"
    assert (
        read_grouped_interaction_frame(root, CASE, ACTOR, role=ROLE, record_ref=ref)["payload"]
        == original
    )
    old = model_debug.LocalModelDebugArchive(root, CASE, None)
    assert old.write_scoping_interaction("assistant_received", {}, original) == {
        "status": "UNSAFE_ENVELOPE",
    }


def test_grouped_refuses_a_quoted_secret_after_json_decoding(tmp_path):
    root = tmp_path / "debug"
    archive = make(root)
    body = proposal(args=r'"fixtur\u0065-api-key"')
    assert append(archive, "assistant_received", body) == {"status": "SENSITIVE_CONTENT"}
    assert not root.exists()



async def test_role_yield_keeps_actual_frame_addresses_not_the_previous_grant(tmp_path):
    from anthill.host.loop import run_agent_turns
    from anthill.host.session import RoleSession
    from anthill.host.structured import NativeHistoryBatch

    general, verifier = RoleSession(), RoleSession()
    root = tmp_path / "session"
    archive = make(root)
    private_text = "private outcome from earlier authorization"
    pair = proposal(), tool(status="REJECTED", reason=private_text)
    grant = NativeHistoryBatch("r1", pair, lambda: None, actor=ACTOR)

    async def first(_):
        for kind, frame in zip(("assistant_received", "tool_outcome"), pair, strict=True):
            pointer = append(archive, kind, frame)
            general.remember(kind, "r1", frame, pointer, actor=ACTOR)
        general.native_history.append(grant)
        raise TimeoutError

    async def next_request(_):
        assert not general.native_history and not verifier.records
        assert general.project()["prior_role_interactions"] == ({"tool": "look", "status": "REJECTED"},)
        assert private_text not in repr(general.project())
        records = general.records[ACTOR, "r1"]
        assert [kind for kind, _ in records] == ["assistant_received", "tool_outcome"]
        assert [read_grouped_interaction_frame(root, CASE, ACTOR, role=ROLE, record_ref=ptr)["payload"]
                for _, ptr in records] == list(pair)
        return "verified"

    with pytest.raises(TimeoutError):
        await run_agent_turns(general, first)
    assert await run_agent_turns(general, next_request) == "verified"
