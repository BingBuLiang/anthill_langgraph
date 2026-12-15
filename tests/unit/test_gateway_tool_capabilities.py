"""Adapter declarations narrow, but never replace, normal read admission."""

import pytest

from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.observations import ObservationStatus
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.network.cli_policy import CommandSafetyPolicy
from anthill.network.errors import UnsupportedCapability
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import READ_CLI, ReadRequest, ReadScope

_ROUTE = ReadRequest(
    request_id="route",
    case_id="case",
    device="R1",
    operation=READ_BGP_ROUTE,
    scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
    args={"prefix": "192.0.2.0/24"},
)
_CLI = ReadRequest(
    request_id="cli",
    case_id="case",
    device="R1",
    operation=READ_CLI,
    args={"command": "show version"},
)


def _bind(*, policy=True, **declarations):
    task = TaskContract(
        question="Which route is missing?",
        goal=DiagnosisGoal.single_symptom("Route missing"),
        readable_devices=frozenset({"R1"}),
        allowed_operations=frozenset({READ_BGP_ROUTE, READ_CLI}),
    )
    adapter = FakeReadGateway({})
    for name, value in declarations.items():
        setattr(adapter, name, value)
    gateway = GatekeepingReadGateway(
        adapter,
        case=CaseRecord(case_id="case", task=task),
        capabilities=CapabilityRegistry(
            [BgpRouteCapability(parser_version="test", semantic_model_version="test")]
        ),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy(set(task.allowed_operations)),
        cli_policy=CommandSafetyPolicy() if policy else None,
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


@pytest.mark.parametrize("operations", [None, {READ_BGP_ROUTE}])
async def test_declared_or_unspecified_operations_still_require_valid_scope_and_args(operations):
    gateway, adapter = _bind(supported_operations=operations)
    expected = None if operations is None else frozenset(operations)
    assert gateway.supported_operations == expected
    gateway.validate_request(_ROUTE)
    for invalid in ({"scope": ReadScope()}, {"args": {"unknown": True}}):
        with pytest.raises(ContractViolation):
            gateway.validate_request(_ROUTE.model_copy(update=invalid))
    assert not adapter.calls
    assert (await gateway.read(_ROUTE)).status == ObservationStatus.SUCCEEDED
    assert adapter.calls == [_ROUTE]


@pytest.mark.parametrize(
    ("operations", "read"),
    [
        (set(), _ROUTE),
        ({READ_CLI}, _ROUTE),
        ({READ_BGP_ROUTE}, _CLI),
        (set(), _CLI),
    ],
)
async def test_explicit_exclusions_never_dispatch_and_do_not_preempt_permission(operations, read):
    gateway, adapter = _bind(supported_operations=operations)
    assert gateway.supported_operations == frozenset(operations)
    for denied in ({"device": "outside"}, {"case_id": "elsewhere"}):
        with pytest.raises(PermissionDenied):
            gateway.validate_request(read.model_copy(update=denied))
    with pytest.raises(UnsupportedCapability):
        gateway.validate_request(read)
    result = await gateway.read(read)
    assert result.status == ObservationStatus.UNSUPPORTED
    assert result.executor is None and result.collection_started_at is None
    assert not adapter.calls and not gateway.was_dispatched(read.request_id)


@pytest.mark.parametrize("blocked", [{"policy": False}, {"supports_cli": False}])
def test_cli_needs_both_policy_and_adapter_support(blocked):
    gateway, adapter = _bind(
        supported_operations={READ_CLI}, command_catalog={"R1": ("show version",)}, **blocked
    )
    assert not gateway.supports_cli and not gateway.cli_command_examples("R1")
    assert gateway.replay_commands("R1", case_id="case", authorized=True, permits=None) == ()
    with pytest.raises(UnsupportedCapability):
        gateway.admit_cli_request(_CLI)
    assert not adapter.calls


def test_replay_menu_checks_device_role_and_cli_policy_without_executing_commands():
    gateway, adapter = _bind(
        supported_operations={READ_CLI},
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
