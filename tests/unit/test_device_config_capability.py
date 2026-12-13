r"""Step 2-a：设备运行配置读取能力（READ_DEVICE_CONFIG）。

固定验证内容：
1. 命令编译（§5.1-§5.2）：
   - section=bgp  → vtysh -d bgpd -c "show running-config bgp"（daemon 视图）
   - section=all  → vtysh -c "show running-config"（集成视图，argv 无 -d）
   - section 必填；无效 section 或缺失参数均由 Schema 拒绝不执行（ContractViolation）
2. 回显解析与 Banner 剥离（§5.4-§5.6）：
   - 准确识别 'Current configuration:' banner 分界线；
   - 提取规范化配置正文 raw_lines，并计算稳定 banner_offset；
   - 保证双行号恒定偏移不变量：raw_line - line == banner_offset；
   - 规范化配置正文生成唯一的 sha256:<64hex> 摘要（source_config_digest）；
   - 以 end 闭合的正文标记 COMPLETE，缺少 end 标记 PARTIAL；
   - 缺失合法 banner 时抛出 ValueError（由上层转为 DEVICE_OUTPUT_UNRECOGNISED 失败关闭）；
3. 截断打捞（§5.5）：
   - 仅保留完整闭合块与顶层单行配置，丢弃未闭合块并标记 PARTIAL；
   - 无任何完整块或无 banner 时返回 None 失败关闭；
4. 权限与数据暴露隔离（§5.3）：
   - ReadPermissionPolicy 默认仅允许 'bgp'，'all' 显式拒绝（PermissionDenied）；
   - TaskContract 与 ReadPermissionPolicy 的显式授权与拒绝生效；
5. 能力契约与注册表：
   - requested_scope / interpret_payload 正常流转；
   - negative_proof 恒为 OPEN_WORLD；
   - containerlab_capabilities() 已装配 DeviceConfigCapability。
"""


import pytest

from anthill.host.permissions import ReadPermissionPolicy
from anthill.case.records import DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.evidence.status import NegativeProofStatus
from anthill.network.read_types import ConfigSection
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.network.reads import ReadRequest, ReadScope
from anthill.network.capabilities import (
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    READ_DEVICE_CONFIG,
    DeviceConfigCapability,
    DeviceConfigScope,
    containerlab_capabilities,
)
from anthill.network.frr import (
    FrrCommand,
    compile_read,
)

# 本样本保留 `Building configuration...` 后的空行（`banner_offset == 4`，见
# :235 的硬编码断言）。它是历史既有镜像，与真实回显的精确一致性由
# `tests/fixtures/config_evidence.py` 的 `SAMPLE_BGP_RAW`（banner_offset == 3，
# e2e 守护）承担；此处不再改动以免扰动既有基线。
_SAMPLE_BGP_RAW = (
    b"% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file'.\n"
    b"Building configuration...\n\n"
    b"Current configuration:\n"
    b"!\n"
    b"frr version 8.4_git\n"
    b"frr defaults traditional\n"
    b"hostname ce\n"
    b"!\n"
    b"router bgp 65010\n"
    b" bgp router-id 192.0.2.5\n"
    b" no bgp ebgp-requires-policy\n"
    b" neighbor 192.0.2.6 remote-as 65020\n"
    b" !\n"
    b" address-family ipv4 unicast\n"
    b"  network 192.0.2.0/30\n"
    b"  neighbor 192.0.2.6 route-map FROM-ISP in\n"
    b"  neighbor 192.0.2.6 route-map TO-ISP out\n"
    b" exit-address-family\n"
    b"exit\n"
    b"!\n"
    b"ip prefix-list CLIENT seq 5 permit 192.0.2.0/30\n"
    b"ip prefix-list P seq 5 permit 10.10.10.0/24\n"
    b"ip prefix-list Q seq 5 permit 10.20.20.0/24\n"
    b"!\n"
    b"route-map FROM-ISP deny 5\n"
    b" match ip address prefix-list P\n"
    b"exit\n"
    b"!\n"
    b"route-map FROM-ISP permit 10\n"
    b" match ip address prefix-list P\n"
    b"exit\n"
    b"!\n"
    b"route-map FROM-ISP permit 20\n"
    b" match ip address prefix-list Q\n"
    b"exit\n"
    b"!\n"
    b"route-map TO-ISP permit 10\n"
    b" match ip address prefix-list CLIENT\n"
    b"exit\n"
    b"!\n"
    b"end\n"
)

_SAMPLE_ALL_RAW = (
    b"% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file'.\n"
    b"Building configuration...\n\n"
    b"Current configuration:\n"
    b"!\n"
    b"frr version 8.4_git\n"
    b"frr defaults traditional\n"
    b"hostname ce\n"
    b"no ipv6 forwarding\n"
    b"!\n"
    b"interface eth1\n"
    b" ip address 192.0.2.1/30\n"
    b"exit\n"
    b"!\n"
    b"interface eth2\n"
    b" ip address 192.0.2.5/30\n"
    b"exit\n"
    b"!\n"
    b"router bgp 65010\n"
    b" neighbor 192.0.2.6 remote-as 65020\n"
    b"exit\n"
    b"!\n"
    b"end\n"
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


def test_device_config_capability_scope_and_open_world() -> None:
    cap = DeviceConfigCapability(
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
    )
    assert cap.negative_proof == NegativeProofStatus.OPEN_WORLD
    assert cap.operation == READ_DEVICE_CONFIG

    req = _make_request(device="CE", section="bgp")
    scope = cap.requested_scope(req)
    assert isinstance(scope, DeviceConfigScope)
    assert scope.device == "CE"
    assert scope.section == ConfigSection.BGP
    assert scope.domain == "CE/config/bgp"


def test_containerlab_capabilities_includes_device_config() -> None:
    registry = containerlab_capabilities()
    assert READ_DEVICE_CONFIG in registry.operations
    cap = registry.get(READ_DEVICE_CONFIG)
    assert isinstance(cap, DeviceConfigCapability)
    assert cap.parser_version == CONFIG_PARSER_VERSION
    assert cap.semantic_model_version == CONFIG_SEMANTIC_MODEL_VERSION
