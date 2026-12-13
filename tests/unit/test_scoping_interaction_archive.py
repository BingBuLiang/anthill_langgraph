"""Bounds and privacy of the remaining generic debug archive, not a receipt."""

import json
from hashlib import sha256
from stat import S_IMODE

import pytest

from anthill.infrastructure.agent_backends import model_debug
from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive

SCHEMA = json.dumps({"type": "object", "properties": {"kind": {"enum": ["REPORT"]}}})


def write(sink, *, raw='{"kind": "REPORT"}', payload=b"{}", binding=None, schema=SCHEMA):
    return sink.write_call(binding or {}, "private system prompt", payload, schema, raw, ())


def test_private_file_hash_is_current_and_never_represents_delivery(tmp_path):
    archive = tmp_path / "archive"
    sink = LocalModelDebugArchive(archive, "case:offline", None)
    first, second = (write(sink, binding={"ordinal": index}) for index in range(2))
    for index, meta in enumerate((first, second), 1):
        assert meta["status"] == "SAVED"
        path = archive / meta["ref"]
        assert path.name == f"{index:04d}.json"
        assert S_IMODE(path.stat().st_mode) == 0o600
        assert all(S_IMODE(p.stat().st_mode) == 0o700
                   for p in (archive, path.parent, path.parent.parent))
        data = path.read_bytes()
        assert sha256(data).hexdigest() == meta["record_sha256"]
        payload = json.loads(data)
        assert payload["replayable"] is False and "receipt" not in payload
        assert b"private system prompt" not in data


@pytest.mark.parametrize("raw", [
    '{"kind":"REPORT","stdout":"PRIVATE_TEXT"}',
    '{"kind":"REPORT","credential":{"p\\u0061ssword":"PRIVATE_TEXT"}}',
    '{"kind":"REPORT","reasoning_content":"PRIVATE_TEXT"}',
    '{"kind":"REPORT","token":"Bearer PRIVATE_TEXT"}',
    '{"kind":"REPORT","kind":"PRIVATE_TEXT"}',
    '{"kind":"REPORT","score":NaN,"secret":"PRIVATE_TEXT"}',
    '{"kind":"REPORT","secret":"PRIVATE_TEXT",}',
])
def test_raw_unknown_sensitive_or_malformed_values_are_never_archived(tmp_path, raw):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case:offline", None)
    meta = write(sink, raw=raw, payload=b'{"stdout":"PRIVATE_TEXT"}')
    assert meta["status"] == "SAVED"
    content = (root / meta["ref"]).read_bytes()
    assert b"PRIVATE_TEXT" not in content
    assert json.loads(content)["output"]["status"] in {"REDACTED", "UNSAFE_OR_UNPARSEABLE"}


def test_explicit_provider_secret_in_record_prevents_publish(tmp_path):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case:offline", "fixture-private-key")
    assert write(sink, binding={"key": "fixture-private-key"}) == {"status": "SENSITIVE_CONTENT"}
    assert not root.exists()


@pytest.mark.parametrize("invalid", [0, -1, True, 1.0])
def test_private_archive_requires_a_positive_integer_record_limit(tmp_path, invalid):
    with pytest.raises(ValueError, match="positive integer"):
        LocalModelDebugArchive(tmp_path / "debug", "case:offline", None, max_records=invalid)


@pytest.mark.parametrize("limit", [None, 1, 64])
def test_archive_byte_ceilings_are_independent_of_configured_record_count(
    tmp_path, monkeypatch, limit,
):
    root = tmp_path / "debug"
    sink = LocalModelDebugArchive(root, "case:offline", None, max_records=limit)
    assert model_debug.MAX_RECORD_BYTES == 256 * 1024
    assert model_debug.MAX_RUN_BYTES == 2 * 1024 * 1024
    first = write(sink)
    size = (root / first["ref"]).stat().st_size
    if limit == 1:
        assert write(sink) == {"status": "RUN_LIMIT"}
    else:
        monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", size - 1)
        assert write(sink) == {"status": "RECORD_LIMIT"}
        monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", size)
        monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", size * 2)
        assert write(sink)["status"] == "SAVED"
        assert write(sink) == {"status": "RUN_LIMIT"}
