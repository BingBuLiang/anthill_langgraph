"""Structured configuration fixtures for evidence and historical-record tests."""

from datetime import UTC, datetime

from anthill.evidence.status import ObservationStatus
from anthill.network.reads import ReadRequest
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.capabilities import READ_DEVICE_CONFIG, containerlab_capabilities
from anthill.network.frr import compile_read, config_body_digest

#: 与真实 Containerlab CE 的 ``vtysh -d bgpd -c show running-config bgp`` 回显同构的
#: 规范化输入镜像（banner 3 行 → ``banner_offset == 3``，38 行正文，frr 8.4_git，
#: 含 FROM-ISP 导入策略闭包）。注意与 `tests/unit/test_device_config_capability.py`
#: 的 `_SAMPLE_BGP_RAW` 相比**删去了 ``Building configuration...`` 后的空行**，
#: 以对齐真实回显（e2e 守护 `banner_offset == 3`）。
SAMPLE_BGP_RAW = (
    b"% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file'.\n"
    b"Building configuration...\n"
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


def sample_config_payload(*, device: str = "CE", section: str = "bgp") -> dict:
    request = ReadRequest(
        request_id="cfg-sample",
        case_id="case-sample",
        device=device,
        operation=READ_DEVICE_CONFIG,
        args={"section": section},
    )
    return _snapshot_fixture(request, SAMPLE_BGP_RAW)


def produce_sample_records(
    *,
    case_id: str = "case-cfg",
    observation_id: str = "obs:cfg:bgp:1",
    device: str = "CE",
) -> tuple:
    r"""走真实装配：适配器回显载荷 → Slicer → Interpreter → 多条解释记录。

    返回一次观测派生出的全部 `EvidenceRecord`（10 条：1 bgp_peer + 2 绑定 +
    4 route-map 序列 + 3 prefix-list），**不手造任何记录**。
    """
    return produce_config_material(SAMPLE_BGP_RAW, case_id, observation_id, device)[1]


def produce_config_material(raw, case_id, observation_id, device, *, collected_at=None):
    """Exercise the evidence layer with a structured historical observation fixture."""
    capabilities = containerlab_capabilities()
    request = ReadRequest(
        request_id="cfg-sample",
        case_id=case_id,
        device=device,
        operation=READ_DEVICE_CONFIG,
        args={"section": "bgp"},
    )
    payload = _snapshot_fixture(request, raw) | {"config_epoch": "C1", "state_epoch": "S1"}
    interpreter = ObservationInterpreter(capabilities)
    observation = ObservationRecord(
        observation_id=observation_id,
        request_id=request.request_id,
        case_id=case_id,
        device=device,
        operation=READ_DEVICE_CONFIG,
        status=ObservationStatus.SUCCEEDED,
        collected_at=collected_at or datetime.now(UTC),
        payload=payload,
        request=request,
    )
    result = interpreter.interpret_result(request, observation)
    return observation, result.records


def _snapshot_fixture(request, source):
    command = compile_read(request)
    before, _, body = source.decode().partition("Current configuration:\n")
    lines = tuple(body.splitlines())
    return {
        "section": request.args["section"],
        "view": "bgpd" if command.daemon else "integrated-vtysh",
        "daemon": command.daemon,
        "command": " ".join(command.argv()),
        "raw_lines": lines,
        "banner_offset": before.count("\n") + 1,
        "source_config_digest": config_body_digest(lines),
        "completeness": "COMPLETE" if lines and lines[-1] == "end" else "PARTIAL",
        "platform_version": "8.4_git",
    }
