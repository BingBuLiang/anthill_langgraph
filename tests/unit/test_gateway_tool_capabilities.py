"""Adapter declarations narrow, but never replace, normal read admission."""

from functools import partial

import pytest

from anthill.case.records import DiagnosisGoal, TaskContract
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.observations import InMemoryObservationStore, ObservationStatus
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.cli_policy import FRR_READ_POLICY
from anthill.network.errors import UnsupportedRead
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import READ_CLI, ReadRequest

_CLI = ReadRequest(
    request_id="cli",
    case_id="case",
    device="R1",
    command="show version",
)


def _bind(*, policy=True, **declarations):
    task = TaskContract(
        question="Which route is missing?",
        goal=DiagnosisGoal.single_symptom("Route missing"),
        readable_devices=frozenset({"R1"}),
        allowed_operations=frozenset({READ_CLI}),
    )
    adapter = FakeReadGateway({})
    for name, value in declarations.items():
        setattr(adapter, name, value)
    gateway = GatekeepingReadGateway(
        adapter,
        case_id="case",
        observations=InMemoryObservationStore(),
        authorize=partial((ReadPermissionPolicy(set(task.allowed_operations))).check, task),
        cli_policy=FRR_READ_POLICY if policy else None,
        device_platforms={"R1": "frr"},
    )
    return gateway, adapter


@pytest.mark.parametrize(
    ("declarations", "expected"),
    [
        ({}, True),
        ({"command_catalog": None}, True),
        ({"command_catalog": {}}, False),
        ({"command_catalog": {"R1": ("show version",)}}, False),
        ({"command_catalog": {}, "supports_refresh": True}, True),
        ({"supports_refresh": False}, False),
    ],
)
def test_refresh_override_precedes_snapshot_detection(declarations, expected):
    gateway, adapter = _bind(**declarations)
    assert gateway.supports_refresh is expected
    assert not adapter.calls


async def test_permission_precedes_adapter_support():
    gateway, adapter = _bind(supports_cli=False)
    for denied in ({"device": "outside"}, {"case_id": "elsewhere"}):
        with pytest.raises(PermissionDenied):
            gateway.admit_cli_request(_CLI.model_copy(update=denied))
    result = await gateway.read(_CLI)
    assert result.status == ObservationStatus.UNSUPPORTED
    assert result.executor is None and result.collection_started_at is None
    assert not adapter.calls and not gateway.was_dispatched(_CLI.request_id)


@pytest.mark.parametrize("blocked", [{"policy": False}, {"supports_cli": False}])
def test_cli_needs_both_policy_and_adapter_support(blocked):
    gateway, adapter = _bind(command_catalog={"R1": ("show version",)}, **blocked)
    assert not gateway.supports_cli
    assert gateway.replay_commands("R1", case_id="case", authorized=True, permits=None) == ()
    with pytest.raises(UnsupportedRead):
        gateway.admit_cli_request(_CLI)
    assert not adapter.calls


def test_replay_menu_checks_device_role_and_cli_policy_without_executing_commands():
    gateway, adapter = _bind(
        command_catalog={"R1": ("show version", "unrecognized", "show version")},
    )
    assert gateway.supports_cli and not gateway.supports_refresh
    assert gateway.replay_commands("R1", case_id="case", authorized=True, permits=None) == (
        "show version",
    )
    assert gateway.replay_commands("R1", case_id="case", authorized=False, permits=None) == ()
    assert (
        gateway.replay_commands("R1", case_id="case", authorized=True, permits=lambda _: False)
        == ()
    )
    assert gateway.replay_commands("outside", case_id="case", authorized=True, permits=None) == ()
    assert not adapter.calls
