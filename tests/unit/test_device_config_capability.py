"""Device configuration command, request schema and permission boundaries."""

import pytest

from anthill.host.permissions import ReadPermissionPolicy
from anthill.case.records import DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.network.read_types import ConfigSection
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.network.reads import ReadRequest, ReadScope
from anthill.network.capabilities import (
    READ_DEVICE_CONFIG,
    DeviceConfigCapability,
    containerlab_capabilities,
)
from anthill.network.frr import (
    FrrCommand,
    compile_read,
)

def _make_request(
    device: str = "CE",
    section: str | None = "bgp",
    extra_args: dict | None = None,
) -> ReadRequest:
    args: dict = {}
    if section is not None:
        args["section"] = section
    if extra_args:
        args.update(extra_args)
    return ReadRequest(
        request_id="req-cfg-1",
        case_id="case-cfg-test",
        device=device,
        operation=READ_DEVICE_CONFIG,
        scope=ReadScope(),
        args=args,
    )


def _make_task(
    readable_devices: tuple[str, ...] = ("CE", "ISP"),
    allowed_sections: tuple[str, ...] = ("bgp",),
    denied_sections: tuple[str, ...] = (),
) -> TaskContract:
    symptom = ReportedSymptom(
        symptom_id="sym-1",
        description="BGP unreachable",
        object_hints=("CE",),
    )
    return TaskContract(
        question="Check BGP config",
        goal=DiagnosisGoal(symptoms=(symptom,)),
        readable_devices=frozenset(readable_devices),
        allowed_operations=frozenset({READ_DEVICE_CONFIG}),
        allowed_config_sections=frozenset(allowed_sections),
        denied_config_sections=frozenset(denied_sections),
    )


# ======================================================================
# 1. 命令编译测试（§5.1 - §5.2）
# ======================================================================


def test_compile_read_bgp_section() -> None:
    req = _make_request(device="CE", section="bgp")
    cmd = compile_read(req)
    assert isinstance(cmd, FrrCommand)
    assert cmd.operation == READ_DEVICE_CONFIG
    assert cmd.daemon == "bgpd"
    assert cmd.command == "show running-config bgp"
    assert cmd.section == ConfigSection.BGP
    assert cmd.argv() == ("vtysh", "-d", "bgpd", "-c", "show running-config bgp")


def test_compile_read_all_section() -> None:
    req = _make_request(device="CE", section="all")
    cmd = compile_read(req)
    assert isinstance(cmd, FrrCommand)
    assert cmd.operation == READ_DEVICE_CONFIG
    assert cmd.daemon is None
    assert cmd.command == "show running-config"
    assert cmd.section == ConfigSection.ALL
    # 关键断言：argv 中不含 -d
    assert cmd.argv() == ("vtysh", "-c", "show running-config")


def test_compile_read_invalid_section_rejected() -> None:
    req = _make_request(device="CE", section="ospf")
    with pytest.raises(ContractViolation, match="invalid READ_DEVICE_CONFIG section"):
        compile_read(req)


def test_compile_read_missing_section_rejected() -> None:
    req = _make_request(device="CE", section=None)
    with pytest.raises(ContractViolation, match="requires 'section' parameter"):
        compile_read(req)


def test_compile_read_extra_arguments_rejected() -> None:
    req = _make_request(device="CE", section="bgp", extra_args={"extra": "forbidden"})
    with pytest.raises(ContractViolation, match="accepts only the 'section' parameter"):
        compile_read(req)


# ======================================================================
# 2. 回显解析、Banner 剥离与摘要基准（§5.4 - §5.6）
# ======================================================================


# ======================================================================
# 3. 截断打捞（§5.5）
# ======================================================================


# ======================================================================
# 4. 权限与数据暴露隔离测试（§5.3）
# ======================================================================


def test_permission_policy_requires_explicit_bgp_authorization() -> None:
    task = _make_task(readable_devices=("CE",), allowed_sections=("bgp",))
    req = _make_request(device="CE", section="bgp")
    with pytest.raises(PermissionDenied, match="config section not allowed by policy: bgp"):
        ReadPermissionPolicy(supported_operations={READ_DEVICE_CONFIG}).check(task, req)
    policy = ReadPermissionPolicy(
        supported_operations={READ_DEVICE_CONFIG}, allowed_config_sections={"bgp"},
    )
    policy.check(task, req)
    with pytest.raises(PermissionDenied, match="config section not allowed by task: bgp"):
        policy.check(_make_task(readable_devices=("CE",), allowed_sections=()), req)


def test_permission_policy_denies_all_by_default() -> None:
    # 默认策略未显式授权 'all'
    policy = ReadPermissionPolicy(supported_operations={READ_DEVICE_CONFIG})
    task = _make_task(readable_devices=("CE",), allowed_sections=("bgp",))
    req = _make_request(device="CE", section="all")
    with pytest.raises(PermissionDenied, match="config section not allowed"):
        policy.check(task, req)


def test_permission_policy_allows_all_with_explicit_authorization() -> None:
    # 策略与任务均显式授权 'all'
    policy = ReadPermissionPolicy(
        supported_operations={READ_DEVICE_CONFIG},
        allowed_config_sections={"bgp", "all"},
    )
    task = _make_task(readable_devices=("CE",), allowed_sections=("bgp", "all"))
    req = _make_request(device="CE", section="all")
    policy.check(task, req)


def test_permission_policy_denies_explicitly_denied_section() -> None:
    policy = ReadPermissionPolicy(
        supported_operations={READ_DEVICE_CONFIG},
        allowed_config_sections={"bgp", "all"},
        denied_config_sections={"all"},
    )
    task = _make_task(readable_devices=("CE",), allowed_sections=("bgp", "all"))
    req = _make_request(device="CE", section="all")
    with pytest.raises(PermissionDenied, match="config section denied by policy: all"):
        policy.check(task, req)


# ======================================================================
# 5. 能力契约与注册表（Capability Contract）
# ======================================================================


def test_registered_device_config_validates_reads_without_a_result_parser() -> None:
    registry = containerlab_capabilities()
    assert READ_DEVICE_CONFIG in registry.operations
    capability = registry.get(READ_DEVICE_CONFIG)
    assert isinstance(capability, DeviceConfigCapability)
    assert capability.required_parameters == ("section",)
    capability.validate_request(_make_request(device="CE", section="bgp"))
    with pytest.raises(ContractViolation):
        capability.validate_request(_make_request(device="CE", section="not-a-section"))
    assert not hasattr(capability, "interpret_payload")
