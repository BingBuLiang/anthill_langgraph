import pytest

from anthill.evidence.observations import ObservationStatus
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.gateway import ReadGateway
from anthill.network.reads import ReadRequest


def test_fake_read_gateway_satisfies_protocol() -> None:
    gateway = FakeReadGateway(responses={})
    assert isinstance(gateway, ReadGateway)


@pytest.mark.asyncio
async def test_fake_read_gateway_read() -> None:
    responses = {
        ("core-1", "show bgp summary"): {"stdout": "10.0.0.1\n10.0.0.2"},
    }
    gateway = FakeReadGateway(responses=responses)

    req = ReadRequest(
        request_id="req-123",
        case_id="case-456",
        device="core-1",
        command="show bgp summary",
    )

    obs = await gateway.read(req)

    assert obs.observation_id == "obs:req-123"
    assert obs.request_id == "req-123"
    assert obs.case_id == "case-456"
    assert obs.device == "core-1"
    assert obs.operation == "READ_CLI"
    assert obs.status is ObservationStatus.SUCCEEDED
    assert obs.payload == {"executed_command": req.command, "cli_status": "OUTPUT_PRESENT"}
    assert len(gateway.calls) == 1
    assert gateway.calls[0] == req


async def test_device_and_command_are_independent_archive_keys(tmp_path):
    from anthill.evidence.observations import InMemoryObservationStore
    from anthill.evidence.raw_outputs import RawOutputStore
    from anthill.network.cli_policy import FRR_READ_POLICY
    from anthill.network.gateway import GatekeepingReadGateway

    outputs = RawOutputStore(tmp_path / "outputs", "case")
    values = {
        ("A", "show version"): "A version",
        ("B", "show version"): "B version",
        ("B", "show ip route"): "B routes",
        ("A", "show ip route"): "",
    }
    adapter = FakeReadGateway({k: {"stdout": v} for k, v in values.items()}, raw_outputs=outputs)

    def authorize(request):
        assert request.device in {"A", "B"}

    gateway = GatekeepingReadGateway(
        adapter,
        case_id="case",
        observations=InMemoryObservationStore(),
        authorize=authorize,
        raw_outputs=outputs,
        cli_policy=FRR_READ_POLICY,
        device_platforms={"A": "frr", "B": "frr"},
    )
    for index, ((device, command), expected) in enumerate(values.items()):
        request = ReadRequest(case_id="case", request_id=str(index), device=device, command=command)
        row = await gateway.read(request)
        assert row.matches_request(request)
        assert row.payload["cli_status"] == ("OUTPUT_PRESENT" if expected else "EMPTY_OUTPUT")
        assert row.usable_stdout == bool(expected)
        [ref] = row.raw_output_refs
        if expected:
            assert outputs.read_lines(ref.digest, ref.captured_bytes, 1).data == expected.encode()
    assert len(adapter.calls) == len(values)
