"""Integration tests for READ_CLI Gateway, Transport, Observation, and authorized recovery."""

from __future__ import annotations

from functools import partial
from pathlib import Path

import pytest

from anthill.case.records import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.evidence.observations import InMemoryObservationStore, ObservationStatus
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.cli_policy import FRR_READ_POLICY
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import READ_CLI, ReadRequest


def _make_case(
    *,
    allowed_operations: tuple[str, ...] = (READ_CLI,),
    denied_operations: tuple[str, ...] = (),
    readable_devices: tuple[str, ...] = ("CE",),
    denied_read_devices: tuple[str, ...] = (),
) -> CaseRecord:
    return CaseRecord(
        case_id="case-p1-1",
        task=TaskContract(
            question="Check OSPF neighbor on CE",
            goal=DiagnosisGoal(
                symptoms=(
                    ReportedSymptom(symptom_id="sym-1", description="OSPF adjacency down on CE"),
                )
            ),
            readable_devices=readable_devices,
            denied_read_devices=denied_read_devices,
            allowed_operations=allowed_operations,
            denied_operations=denied_operations,
        ),
    )


async def test_business_permissions_do_not_imply_read_cli_and_denials_never_dispatch(
    tmp_path: Path,
) -> None:
    adapter = FakeReadGateway({("CE", "show version"): FakeResponse()})
    case_no_cli = _make_case(allowed_operations=())
    gw = GatekeepingReadGateway(
        adapter,
        cli_policy=FRR_READ_POLICY,
        device_platforms={"CE": "frr"},
        case_id=case_no_cli.case_id,
        observations=InMemoryObservationStore(),
        authorize=partial(
            (ReadPermissionPolicy(set(case_no_cli.task.allowed_operations))).check, case_no_cli.task
        ),
    )
    obs = await gw.read(
        ReadRequest(
            case_id=case_no_cli.case_id,
            request_id="req-no-cli",
            device="CE",
            command="show ip ospf neighbor json",
        )
    )
    assert obs.status is ObservationStatus.UNSUPPORTED
    assert obs.executor is None
    assert not adapter.calls

    # Unsafe command denied by CommandSafetyPolicy without touching Transport
    case_with_cli = _make_case(allowed_operations=(READ_CLI,))
    gw2 = GatekeepingReadGateway(
        adapter,
        cli_policy=FRR_READ_POLICY,
        device_platforms={"CE": "frr"},
        case_id=case_with_cli.case_id,
        observations=InMemoryObservationStore(),
        authorize=partial((ReadPermissionPolicy({READ_CLI})).check, case_with_cli.task),
    )
    unsafe_obs = await gw2.read(
        ReadRequest(
            case_id=case_with_cli.case_id,
            request_id="req-unsafe",
            device="CE",
            command="configure terminal",
        )
    )
    assert unsafe_obs.status is ObservationStatus.PERMISSION_DENIED
    assert unsafe_obs.executor is None
    assert not adapter.calls

    # Unauthorized device denied without touching Transport
    unauth_obs = await gw2.read(
        ReadRequest(
            case_id=case_with_cli.case_id,
            request_id="req-unauth-dev",
            device="ISP",
            command="show ip ospf neighbor json",
        )
    )
    assert unauth_obs.status is ObservationStatus.PERMISSION_DENIED
    assert unauth_obs.executor is None
    assert not adapter.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "task_sections", "policy_sections", "denied_sections", "allowed"),
    [
        ("show running-config bgpd", {"bgp"}, {"bgp"}, set(), True),
        ("show  running-config  ospfd", {"bgp"}, {"bgp", "ospf"}, set(), False),
        ("show running-config ospfd", {"ospf"}, {"bgp"}, set(), False),
        ("show running-config ospfd", {"ospf"}, {"ospf"}, set(), True),
        ("show running-config ospf6d", {"ospf6"}, {"ospf6"}, set(), True),
        ("show running-config zebra", {"zebra"}, {"zebra"}, {"zebra"}, False),
        ("show running-config", {"all"}, {"all"}, set(), False),
    ],
)
async def test_cli_config_sections_require_task_and_policy_authorization(
    tmp_path: Path,
    command: str,
    task_sections: set[str],
    policy_sections: set[str],
    denied_sections: set[str],
    allowed: bool,
) -> None:
    adapter = FakeReadGateway({("CE", command): FakeResponse()})
    case = _make_case(allowed_operations=(READ_CLI,))
    case = case.model_copy(
        update={
            "task": case.task.model_copy(
                update={"allowed_config_sections": frozenset(task_sections)},
            )
        }
    )
    gateway = GatekeepingReadGateway(
        adapter,
        cli_policy=FRR_READ_POLICY,
        device_platforms={"CE": "frr"},
        case_id=case.case_id,
        observations=InMemoryObservationStore(),
        authorize=partial(
            (
                ReadPermissionPolicy(
                    {READ_CLI},
                    allowed_config_sections=policy_sections,
                    denied_config_sections=denied_sections,
                )
            ).check,
            case.task,
        ),
    )
    obs = await gateway.read(
        ReadRequest(
            case_id=case.case_id,
            request_id="config-read",
            device="CE",
            command=command,
        )
    )
    assert obs.status is (
        ObservationStatus.SUCCEEDED if allowed else ObservationStatus.PERMISSION_DENIED
    )
    assert bool(adapter.calls) is allowed


@pytest.mark.asyncio
async def test_cli_config_task_deny_prevents_dispatch(tmp_path: Path) -> None:
    adapter = FakeReadGateway({("CE", "show version"): FakeResponse()})
    case = _make_case(allowed_operations=(READ_CLI,))
    case = case.model_copy(
        update={
            "task": case.task.model_copy(
                update={"denied_config_sections": frozenset({"ospf"})},
            )
        }
    )
    gateway = GatekeepingReadGateway(
        adapter,
        cli_policy=FRR_READ_POLICY,
        device_platforms={"CE": "frr"},
        case_id=case.case_id,
        observations=InMemoryObservationStore(),
        authorize=partial(
            (ReadPermissionPolicy({READ_CLI}, allowed_config_sections={"ospf"})).check, case.task
        ),
    )
    obs = await gateway.read(
        ReadRequest(
            case_id=case.case_id,
            request_id="denied-config",
            device="CE",
            command="show running-config ospfd",
        )
    )
    assert obs.status is ObservationStatus.PERMISSION_DENIED
    assert not adapter.calls
