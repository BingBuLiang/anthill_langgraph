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

import hashlib
import json

import pytest

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.enums import (
    ConfigSection,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
)
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import (
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    READ_DEVICE_CONFIG,
    ConfigSnapshotResponse,
    DeviceConfigCapability,
    DeviceConfigScope,
    containerlab_capabilities,
)
from anthill.network.frr import (
    FrrCommand,
    compile_read,
    parse_read,
    salvage_truncated_read,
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


def test_parse_read_bgp_config_full() -> None:
    req = _make_request(device="CE", section="bgp")
    cmd = compile_read(req)
    payload = parse_read(cmd, _SAMPLE_BGP_RAW)

    # 验证符合 ConfigSnapshotResponse
    snapshot = ConfigSnapshotResponse.model_validate(payload)
    assert snapshot.section == ConfigSection.BGP
    assert snapshot.view == "bgpd"
    assert snapshot.daemon == "bgpd"
    assert snapshot.command == "vtysh -d bgpd -c show running-config bgp"
    assert snapshot.completeness == CoverageCompleteness.COMPLETE
    assert snapshot.platform_version == "8.4_git"

    # Banner 剥离与行偏移
    # 样本前 4 行为 stderr 错误与 vtysh banner
    assert snapshot.banner_offset == 4
    assert snapshot.raw_lines[0] == "!"
    assert snapshot.raw_lines[1] == "frr version 8.4_git"
    assert snapshot.raw_lines[-1] == "end"

    # 双行号偏移不变量验证：raw_line == line + banner_offset
    raw_lines_all = _SAMPLE_BGP_RAW.decode("utf-8").splitlines()
    for line_idx, line_content in enumerate(snapshot.raw_lines, start=1):
        raw_line_idx = line_idx + snapshot.banner_offset
        assert raw_lines_all[raw_line_idx - 1] == line_content

    # source_config_digest 严格哈希规范化正文
    expected_digest = (
        "sha256:" + hashlib.sha256("\n".join(snapshot.raw_lines).encode("utf-8")).hexdigest()
    )
    assert snapshot.source_config_digest == expected_digest


def test_parse_read_all_config_full() -> None:
    req = _make_request(device="CE", section="all")
    cmd = compile_read(req)
    payload = parse_read(cmd, _SAMPLE_ALL_RAW)

    snapshot = ConfigSnapshotResponse.model_validate(payload)
    assert snapshot.section == ConfigSection.ALL
    assert snapshot.view == "integrated-vtysh"
    assert snapshot.daemon is None
    assert snapshot.command == "vtysh -c show running-config"
    assert snapshot.completeness == CoverageCompleteness.COMPLETE
    assert any("interface eth1" in line for line in snapshot.raw_lines)


def test_parse_read_missing_end_marks_partial() -> None:
    # 移除最后的 'end' 行
    raw_no_end = _SAMPLE_BGP_RAW.replace(b"end\n", b"")
    cmd = compile_read(_make_request(device="CE", section="bgp"))
    payload = parse_read(cmd, raw_no_end)

    snapshot = ConfigSnapshotResponse.model_validate(payload)
    assert snapshot.completeness == CoverageCompleteness.PARTIAL


def test_parse_read_unrecognised_banner_fails() -> None:
    # 破坏 banner，使其不包含 'Current configuration:'
    bad_raw = b"Some corrupted device output without standard marker\nrouter bgp 65010\nend\n"
    cmd = compile_read(_make_request(device="CE", section="bgp"))
    with pytest.raises(ValueError, match="unrecognised banner"):
        parse_read(cmd, bad_raw)


def test_parse_read_non_utf8_fails() -> None:
    bad_raw = b"\xff\xfe\x00\x00corrupt"
    cmd = compile_read(_make_request(device="CE", section="bgp"))
    with pytest.raises(ValueError, match="not valid UTF-8"):
        parse_read(cmd, bad_raw)


# ======================================================================
# 3. 截断打捞（§5.5）
# ======================================================================


def test_salvage_truncated_config_keeps_closed_blocks() -> None:
    # 截断在 route-map FROM-ISP deny 5 中间，未出现 exit
    truncated_raw = b"""Building configuration...

Current configuration:
!
hostname ce
!
ip prefix-list CLIENT seq 5 permit 192.0.2.0/30
!
route-map FROM-ISP deny 5
 match ip address prefix-list P
"""
    cmd = compile_read(_make_request(device="CE", section="bgp"))
    salvaged = salvage_truncated_read(cmd, truncated_raw)
    assert salvaged is not None

    snapshot = ConfigSnapshotResponse.model_validate(salvaged)
    assert snapshot.completeness == CoverageCompleteness.PARTIAL
    # 未闭合的 route-map 块被丢弃，不进入 raw_lines
    assert not any("route-map FROM-ISP deny 5" in line for line in snapshot.raw_lines)
    # 闭合的独立单行配置被保留
    assert any("hostname ce" in line for line in snapshot.raw_lines)
    assert any("ip prefix-list CLIENT" in line for line in snapshot.raw_lines)
    assert "salvaged_from_truncated_output" in snapshot.diagnostics


def test_salvage_truncated_config_without_banner_returns_none() -> None:
    truncated_no_banner = b"Building configuration...\nrouter bgp 65010\n"
    cmd = compile_read(_make_request(device="CE", section="bgp"))
    assert salvage_truncated_read(cmd, truncated_no_banner) is None


# ======================================================================
# 4. 权限与数据暴露隔离测试（§5.3）
# ======================================================================


def test_permission_policy_allows_bgp_by_default() -> None:
    policy = ReadPermissionPolicy(supported_operations={READ_DEVICE_CONFIG})
    task = _make_task(readable_devices=("CE",), allowed_sections=("bgp",))
    req = _make_request(device="CE", section="bgp")
    # 默认允许 bgp，不抛出异常
    policy.check(task, req)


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


def test_device_config_capability_interpret_payload() -> None:
    cap = DeviceConfigCapability(
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
    )
    req = _make_request(device="CE", section="bgp")
    cmd = compile_read(req)
    payload = parse_read(cmd, _SAMPLE_BGP_RAW)

    result = cap.interpret_payload(req, payload)
    assert result.status.value == "ACQUIRED"
    assert result.coverage is not None
    assert result.coverage.domain == "CE/config/bgp"
    assert result.coverage.completeness == CoverageCompleteness.COMPLETE
    assert result.coverage.negative_proof == NegativeProofStatus.OPEN_WORLD
    # 2-c：一次配置观测派生多条 EXPLICIT_CONFIG 事实草稿（BGP 邻居 / 邻居↔策略
    # 绑定 / route-map 条目 / prefix-list）。真实样本切片得到 10 条。
    drafts = result.evidence
    assert len(drafts) == 10
    assert all(draft.origin is EvidenceOrigin.EXPLICIT_CONFIG for draft in drafts)
    # 全部草稿共享同一配置摘要，且每个片段都有精确 source_span（双行号，banner 偏移恒定）。
    assert len({draft.source_config_digest for draft in drafts}) == 1
    assert all(draft.source_span is not None for draft in drafts)
    for draft in drafts:
        span = draft.source_span
        assert span is not None
        assert span.raw_line_start - span.line_start == span.raw_line_end - span.line_end
        assert span.raw_line_start - span.line_start == payload["banner_offset"]
    # fact 只放结构化语义，绝不复制配置正文。
    for draft in drafts:
        assert "route-map FROM-ISP deny 5" not in json.dumps(draft.fact, ensure_ascii=False)
    # per-object subject_key 稳定且互相可区分：peer/binding 同键，FROM-ISP import 与
    # TO-ISP export 各一键，prefix-list 3 键。
    subjects = [draft.subject_key for draft in drafts]
    assert len(set(subjects)) == 6
    # 幂等：同一观测重复解释产出完全相同的草稿序列。
    again = cap.interpret_payload(req, payload)
    assert again.evidence == drafts


def test_containerlab_capabilities_includes_device_config() -> None:
    registry = containerlab_capabilities()
    assert READ_DEVICE_CONFIG in registry.operations
    cap = registry.get(READ_DEVICE_CONFIG)
    assert isinstance(cap, DeviceConfigCapability)
    assert cap.parser_version == CONFIG_PARSER_VERSION
    assert cap.semantic_model_version == CONFIG_SEMANTIC_MODEL_VERSION
