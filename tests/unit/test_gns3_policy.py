"""Offline tests for the reviewed platform read-only CLI policies."""

from __future__ import annotations

import pytest

from anthill.gns3.policy import (
    GNS3_READ_POLICY,
    VPCS_CLI_POLICY_VERSION,
    VPCS_COMMAND_EXAMPLES,
    VPCS_READ_POLICY,
    Gns3ReadPolicy,
)


@pytest.mark.parametrize(
    ("command", "family"),
    [
        ("show", "vpcs_summary"),
        ("show ip", "vpcs_ip"),
        ("show ip all", "vpcs_ip_all"),
        ("show ipv6", "vpcs_ipv6"),
        ("show ipv6 all", "vpcs_ipv6_all"),
        ("show arp", "vpcs_arp"),
        ("show version", "vpcs_version"),
    ],
)
def test_admits_reviewed_vpcs_commands(command: str, family: str) -> None:
    decision = VPCS_READ_POLICY.admit(platform="vpcs", command=command)
    assert decision.admitted is True
    assert decision.policy_version == VPCS_CLI_POLICY_VERSION
    assert decision.normalized_command == command
    assert decision.command_family == family
    assert decision.output_format == "text"
    assert decision.argv is None


def test_normalizes_extra_spaces() -> None:
    decision = VPCS_READ_POLICY.admit(platform="vpcs", command="  show   ip   all  ")
    assert decision.admitted is True
    assert decision.normalized_command == "show ip all"
    assert decision.requested_command == "  show   ip   all  "


@pytest.mark.parametrize(
    ("command", "reason_code"),
    [
        ("ip 192.168.1.50/24 255.255.255.0 192.168.1.1", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("ip dhcp", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("set name PC9", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("clear ip", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("save", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("load conf.txt", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("ping 192.168.1.12", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("quit", "MODE_SWITCH_OR_WRITE_DENIED"),
        ("show history", "SENSITIVE_COMMAND_DENIED"),
        ("show dump", "COMMAND_FAMILY_DENIED"),
        ("sh ip", "COMMAND_FAMILY_DENIED"),
        ("SHOW IP", "COMMAND_FAMILY_DENIED"),
        ("show ip route", "COMMAND_FAMILY_DENIED"),
        ("show running-config", "COMMAND_FAMILY_DENIED"),
        ("help", "COMMAND_FAMILY_DENIED"),
        ("version", "COMMAND_FAMILY_DENIED"),
        ("show ip; quit", "UNSAFE_SYNTAX"),
        ("show ip | include NAME", "UNSAFE_SYNTAX"),
        ("show ip\nquit", "UNSAFE_SYNTAX"),
        ("show ip `id`", "UNSAFE_SYNTAX"),
        ("show ip $(id)", "UNSAFE_SYNTAX"),
    ],
)
def test_denies_non_read_commands(command: str, reason_code: str) -> None:
    decision = VPCS_READ_POLICY.admit(platform="vpcs", command=command)
    assert decision.admitted is False
    assert decision.reason_code == reason_code
    assert decision.normalized_command is None


def test_denies_non_ascii_overlong_and_non_string_commands() -> None:
    assert VPCS_READ_POLICY.admit(platform="vpcs", command="show ip").admitted is True
    assert VPCS_READ_POLICY.admit(platform="vpcs", command="").reason_code == "EMPTY_COMMAND"
    assert VPCS_READ_POLICY.admit(platform="vpcs", command="   ").reason_code == "EMPTY_COMMAND"
    assert VPCS_READ_POLICY.admit(
        platform="vpcs", command="show " + "i" * 300,
    ).reason_code == "COMMAND_TOO_LONG"
    assert VPCS_READ_POLICY.admit(
        platform="vpcs", command="show ip\x07",
    ).reason_code == "UNSAFE_SYNTAX"
    assert VPCS_READ_POLICY.admit(
        platform="vpcs", command="show ipé",
    ).reason_code == "UNSAFE_SYNTAX"
    assert VPCS_READ_POLICY.admit(platform="vpcs", command=None).reason_code == "INVALID_COMMAND"


@pytest.mark.parametrize("platform", [None, "", "frr", "huawei-vrp-ctbench", "cisco"])
def test_rejects_unattested_platforms(platform) -> None:
    decision = VPCS_READ_POLICY.admit(platform=platform, command="show ip")
    assert decision.admitted is False
    assert decision.reason_code == "UNSUPPORTED_PLATFORM"


def test_dispatch_policy_routes_by_platform() -> None:
    admitted = GNS3_READ_POLICY.admit(platform="vpcs", command="show ip")
    assert admitted.admitted is True and admitted.command_family == "vpcs_ip"
    assert GNS3_READ_POLICY.admit(platform="frr", command="show ip route").reason_code == (
        "UNSUPPORTED_PLATFORM"
    )
    assert GNS3_READ_POLICY.admit(platform=None, command="show ip").reason_code == (
        "UNSUPPORTED_PLATFORM"
    )
    assert GNS3_READ_POLICY.platforms() == ("vpcs",)
    assert GNS3_READ_POLICY.commands_for("vpcs") == VPCS_COMMAND_EXAMPLES
    assert GNS3_READ_POLICY.commands_for("frr") == ()
    for command in VPCS_COMMAND_EXAMPLES:
        assert GNS3_READ_POLICY.admit(platform="vpcs", command=command).admitted is True


def test_dispatch_policy_accepts_additional_reviewed_platforms() -> None:
    from anthill.gns3.policy import VPCS_READ_POLICY as vpcs

    policy = Gns3ReadPolicy({"vpcs": vpcs})
    decision = policy.admit(platform="VPCS", command="show version")
    assert decision.admitted is True
    assert decision.command_family == "vpcs_version"
