import json
from http.client import IncompleteRead

import pytest

from anthill.network.reads import READ_CLI, ReadRequest
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment, CONFIG_CAPTURE
from anthill.network.raw_outputs import RawOutputStore


class Response:
    code = 200

    def __init__(self, chunks):
        self.chunks = iter(chunks)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size):
        item = next(self.chunks)
        if isinstance(item, Exception):
            raise item
        assert len(item) <= size
        return item


@pytest.mark.parametrize("failure,expected", [
    (TimeoutError(), "TIMEOUT"),
    (IncompleteRead(b"partial", 7), "CONNECTION_FAILED"),
])
def test_transport_preserves_received_chunks_on_failure(monkeypatch, failure, expected):
    response = Response([b"prefix", failure])
    monkeypatch.setattr("anthill.ctbench.client.build_opener", lambda *_: type(
        "Opener", (), {"open": lambda self, *args, **kwargs: response})())
    reply = CTBenchClient()._request("/ip/health", None)
    assert reply.error == expected and reply.status == 200
    assert reply.body == b"prefix" + (b"partial" if isinstance(failure, IncompleteRead) else b"")


def test_transport_retains_overflow_byte_and_marks_truncated(monkeypatch):
    response = Response([b"x" * 1025])
    monkeypatch.setattr("anthill.ctbench.client.build_opener", lambda *_: type(
        "Opener", (), {"open": lambda self, *args, **kwargs: response})())
    reply = CTBenchClient(max_response_bytes=1024)._request("/ip/health", None)
    assert reply.body == b"x" * 1025 and reply.truncated


class Replay:
    def __init__(self, reply):
        self.reply = reply

    async def request(self, path, payload=None):
        if path.endswith("health"):
            return HTTPReply(200, b'{"status":"ok"}')
        if path.endswith("get_devices_list"):
            return HTTPReply(200, json.dumps({"status": "success", "question_id": 1,
                "device_count": 2, "devices": ["Core_SW_01", "Core_SW_02"]}).encode())
        return self.reply


@pytest.mark.parametrize("command,reply", [
    ("display vlan", HTTPReply(200, b"partial", error="TIMEOUT")),
    ("display vlan", HTTPReply(200, b"invalid json")),
    (CONFIG_CAPTURE, HTTPReply(200, b"private partial", error="TIMEOUT")),
])
async def test_failed_capture_has_restricted_audit_reference(tmp_path, command, reply):
    archive = RawOutputStore(tmp_path / "raw", "case:1")
    session = (await CTBenchEnvironment(Replay(reply), 1, {"CORE_SW_01": (command,)}).connect()).with_raw_outputs(archive)
    request = ReadRequest(request_id="r", case_id="case:1", device="CORE_SW_01",
                          operation=READ_CLI, args={"command": command})
    result = await session.read(request)
    ref = result.payload["http_body_capture"]
    assert ref["access"] == "RESTRICTED_AUDIT"
    assert archive._verified(ref["digest"], ref["captured_bytes"]) == reply.body
    assert ref["capture_complete"] == (reply.error is None)
    if reply.error is None:
        assert not result.raw_output_refs
    else:
        stderr, = result.raw_output_refs
        assert stderr.stream == "stderr" and stderr.digest == ref["digest"]
        assert stderr.capture_complete is False
