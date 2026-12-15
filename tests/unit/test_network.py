import pytest

from anthill.evidence.observations import ObservationStatus
from anthill.network.reads import ReadRequest, ReadScope
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.gateway import ReadGateway


def test_fake_read_gateway_satisfies_protocol() -> None:
    gateway = FakeReadGateway(responses={})
    assert isinstance(gateway, ReadGateway)


@pytest.mark.asyncio
async def test_fake_read_gateway_read() -> None:
    responses = {
        ("core-1", "READ_BGP_PEER"): {"peer_count": 2, "peers": ["10.0.0.1", "10.0.0.2"]},
    }
    gateway = FakeReadGateway(responses=responses)

    req = ReadRequest(
        request_id="req-123",
        case_id="case-456",
        device="core-1",
        operation="READ_BGP_PEER",
        scope=ReadScope(vrf="default"),
        args={"detail": True},
    )

    obs = await gateway.read(req)

    assert obs.observation_id == "obs:req-123"
    assert obs.request_id == "req-123"
    assert obs.case_id == "case-456"
    assert obs.device == "core-1"
    assert obs.operation == "READ_BGP_PEER"
    assert obs.status is ObservationStatus.SUCCEEDED
    assert obs.payload == {"peer_count": 2, "peers": ["10.0.0.1", "10.0.0.2"]}
    assert len(gateway.calls) == 1
    assert gateway.calls[0] == req
