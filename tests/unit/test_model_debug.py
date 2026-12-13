"""Bounded local archives of actual failed model outputs."""

import json

from anthill.infrastructure.agent_backends import model_debug
from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive

SCHEMA = json.dumps({
    "type": "object",
    "properties": {"coverage": {"enum": ["PARTIAL", "FULL_MECHANISM"]},
                   "content": {"type": "string"}},
})
RAW = '{"coverage":"PARTIAL","content":"This free text must be omitted."}'


def test_debug_run_limits_case_isolation_and_unsafe_paths(tmp_path, monkeypatch):
    root = tmp_path / "case.model_debug"

    def write(archive, raw=RAW):
        return archive.write_call({"call_id": "llm:fixture"}, "system", b"{}", SCHEMA, raw, ())

    first = LocalModelDebugArchive(root, "case:one", None)
    info = write(first)
    assert info["status"] == "SAVED"
    first_file = root / str(info["ref"])
    assert b"This free text must be omitted" not in first_file.read_bytes()
    assert first_file.stat().st_mode & 0o777 == 0o600
    size = first_file.stat().st_size
    monkeypatch.setattr(model_debug, "MAX_RUN_BYTES", size + 1)
    assert write(first) == {"status": "RUN_LIMIT"}
    second = LocalModelDebugArchive(root, "case:one", None)
    third = LocalModelDebugArchive(root, "case:two", None)
    second_path = root / str(write(second)["ref"])
    third_path = root / str(write(third)["ref"])
    assert second_path.parent != first_file.parent
    assert second_path.parent.parent == first_file.parent.parent
    assert third_path.parent.parent != first_file.parent.parent

    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", 1)
    assert write(LocalModelDebugArchive(root, "case:three", None)) == {"status": "RECORD_LIMIT"}
    monkeypatch.setattr(model_debug, "MAX_RECORD_BYTES", size + 1)
    link = tmp_path / "alternate"
    link.symlink_to(root, target_is_directory=True)
    assert write(LocalModelDebugArchive(link, "case:three", None)) == {"status": "UNAVAILABLE"}


def test_debug_unparseable_output_records_only_safe_metadata(tmp_path):
    archive = LocalModelDebugArchive(tmp_path / "debug", "case:fixture", "fake-key")
    result = archive.write_call(
        {"call_id": "llm:fixture"}, "system", b"{}", SCHEMA,
        'malformed device output fake-key', (),
    )
    assert result["status"] == "SAVED"
    data = (tmp_path / "debug" / str(result["ref"])).read_bytes()
    assert b"device output" not in data and b"fake-key" not in data
    output = json.loads(data)["output"]
    assert output["status"] == "UNSAFE_OR_UNPARSEABLE"
    assert set(output) == {"sha256", "status"}
