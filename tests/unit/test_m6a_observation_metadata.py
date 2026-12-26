from datetime import UTC, datetime

import pytest

from anthill.evidence.observations import (
    ObservationOrigin, ObservationRecord, RawOutputRef, captured_line_count,
)
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.reads import READ_CLI, ReadRequest


@pytest.mark.parametrize(("data", "count"), [
    (b"", 0), (b"a", 1), (b"a\n", 1), (b"a\nb", 2), (b"a\n\n", 2),
    ("你好\r\n世界".encode(), 2),
])
def test_captured_line_count(data, count):
    assert captured_line_count(data) == count


def test_legacy_metadata_is_preserved_and_exposed():
    payload = {"executed_command": "show x", "config_epoch": "c", "state_epoch": "s",
               "cli_status": "EMPTY_OUTPUT", "source": "legacy", "custom": 3}
    obs = ObservationRecord(
        observation_id="o", request_id="r", case_id="c", device="d", operation=READ_CLI,
        status="SUCCEEDED", collected_at=datetime.now(UTC), payload=payload,
    )
    assert obs.payload == payload
    assert (obs.command, obs.version.config_epoch, obs.source, obs.cli_status) == (
        "show x", "c", "legacy", "EMPTY_OUTPUT",
    )
    assert obs.origin == ObservationOrigin.UNKNOWN
    assert ObservationRecord.model_validate_json(obs.model_dump_json()) == obs


def test_legacy_raw_reference_retains_unknown_line_count():
    raw = RawOutputRef(stream="stdout", digest="a" * 64, captured_bytes=1)
    assert raw.total_lines is None


@pytest.mark.asyncio
async def test_fake_captured_line_count_uses_actual_truncated_bytes(tmp_path):
    request = ReadRequest(request_id="r", case_id="c", device="d", command="show x")
    gateway = FakeReadGateway(
        {("d", "show x"): FakeResponse(payload={"stdout": "一\ntwo"}, truncated=True)},
        raw_outputs=RawOutputStore(tmp_path / "raw", "c"),
    )
    obs = await gateway.read(request)
    raw = obs.raw_output_refs[0]
    assert (raw.total_lines, raw.captured_bytes, raw.truncated, raw.capture_complete) == (
        2, len("一\ntwo".encode()), True, False,
    )
    assert obs.command == request.command
    assert obs.cli_status == "OUTPUT_PRESENT"
