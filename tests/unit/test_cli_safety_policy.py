"""Unit tests for platform-level CommandSafetyPolicy (SDO-P1.2)."""

import pytest

from anthill.network.cli_policy import (
    FRR_READ_POLICY,
    FRR_CLI_POLICY_VERSION,
    FRR_PLATFORM,
)


@pytest.mark.parametrize(
    ("command", "expected_family", "expected_format"),
    [
        ("show version", "system_version", "text"),
        ("show daemons", "system_daemons", "text"),
        ("show ip ospf", "ospf_summary", "text"),
        ("show ip ospf json", "ospf_summary", "json"),
        ("show ip ospf vrf default json", "ospf_summary", "json"),
        ("show ip ospf neighbor", "ospf_neighbor", "text"),
        ("show ip ospf neighbor json", "ospf_neighbor", "json"),
        ("show ip ospf neighbor detail json", "ospf_neighbor", "json"),
        ("show ip ospf neighbor 10.0.0.2 json", "ospf_neighbor", "json"),
        ("show ip ospf interface", "ospf_interface", "text"),
        ("show ip ospf interface eth0 json", "ospf_interface", "json"),
        ("show ip ospf database", "ospf_database", "text"),
        ("show ip ospf database router json", "ospf_database", "json"),
        ("show ip ospf route json", "ospf_route", "json"),
        ("show ip route json", "ip_route", "json"),
        ("show ip route vrf default 10.10.10.0/24 json", "ip_route", "json"),
        ("show ipv6 route ospf6 json", "ipv6_route", "json"),
        ("show interface brief", "interface", "text"),
        ("show interface eth0 json", "interface", "json"),
        ("show bgp summary json", "bgp_summary", "json"),
        ("show bgp vrf default ipv4 unicast neighbors 192.0.2.2 json", "bgp_neighbors", "json"),
        ("show route-map RM_IN json", "route_map", "json"),
        ("show ip prefix-list PL_IN json", "prefix_list", "json"),
        ("show running-config ospfd", "running_config_daemon", "text"),
        ("show running-config bgpd", "running_config_daemon", "text"),
    ],
)
def test_admits_reviewed_frr_commands_without_capability(
    command: str, expected_family: str, expected_format: str
) -> None:
    decision = FRR_READ_POLICY.admit(platform=FRR_PLATFORM, command=command)
    assert decision.admitted is True
    assert decision.policy_version == FRR_CLI_POLICY_VERSION
    assert decision.command_family == expected_family
    assert decision.output_format == expected_format
    assert decision.argv == ("vtysh", "-c", decision.normalized_command)


def test_normalizes_extra_spaces_consistently() -> None:
    decision = FRR_READ_POLICY.admit(
        platform=FRR_PLATFORM, command="  show   ip   ospf   neighbor   json  "
    )
    assert decision.admitted is True
    assert decision.normalized_command == "show ip ospf neighbor json"
    assert decision.argv == ("vtysh", "-c", "show ip ospf neighbor json")


@pytest.mark.parametrize(
    ("platform", "command", "expected_code"),
    [
        (None, "show ip ospf neighbor json", "UNSUPPORTED_PLATFORM"),
        ("cisco_ios", "show ip ospf neighbor json", "UNSUPPORTED_PLATFORM"),
        ("huawei_vrp", "show ip ospf neighbor json", "UNSUPPORTED_PLATFORM"),
        (FRR_PLATFORM, "", "EMPTY_COMMAND"),
        (FRR_PLATFORM, "   ", "EMPTY_COMMAND"),
        (FRR_PLATFORM, "show ip ospf\nconfigure terminal", "UNSAFE_SYNTAX"),
        (FRR_PLATFORM, "show version\n", "UNSAFE_SYNTAX"),
        (FRR_PLATFORM, "show ip ospf; id", "UNSAFE_SYNTAX"),
        (FRR_PLATFORM, "show ip ospf | include Full", "UNSAFE_SYNTAX"),
        (FRR_PLATFORM, "show ip ospf > /tmp/out", "UNSAFE_SYNTAX"),
        (FRR_PLATFORM, "show ip ospf && bash", "UNSAFE_SYNTAX"),
        (FRR_PLATFORM, "show ip ospf $(whoami)", "UNSAFE_SYNTAX"),
        (FRR_PLATFORM, "configure terminal", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "enable", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "write memory", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "clear ip ospf process", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "debug ospf event", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "ping 10.0.0.1", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "traceroute 10.0.0.1", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "bash -c id", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "sh ip ospf", "MODE_SWITCH_OR_WRITE_DENIED"),
        (FRR_PLATFORM, "show running-config", "SENSITIVE_COMMAND_DENIED"),
        (FRR_PLATFORM, "show startup-config", "SENSITIVE_COMMAND_DENIED"),
        (FRR_PLATFORM, "show aaa", "SENSITIVE_COMMAND_DENIED"),
        (FRR_PLATFORM, "show users", "SENSITIVE_COMMAND_DENIED"),
        (FRR_PLATFORM, "show ip ospf neigh", "COMMAND_FAMILY_DENIED"),
        (FRR_PLATFORM, "show mpls ldp neighbor", "COMMAND_FAMILY_DENIED"),
        (FRR_PLATFORM, "show ip ospf neighbor 10.0.0.2 extra", "COMMAND_FAMILY_DENIED"),
    ],
)
def test_denies_unsafe_ambiguous_sensitive_and_unsupported_commands(
    platform: str | None, command: str, expected_code: str
) -> None:
    decision = FRR_READ_POLICY.admit(platform=platform, command=command)
    assert decision.admitted is False
    assert decision.reason_code == expected_code
    assert decision.argv is None
