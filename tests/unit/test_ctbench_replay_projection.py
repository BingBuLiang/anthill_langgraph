"""Replay projection metadata is parser capability, not a diagnosis cue."""

from types import SimpleNamespace

import pytest

from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.ctbench.session import CTBenchSession, CTBenchTopology
from anthill.network.containerlab import LabSnapshot
from anthill.network.vrp_topology import PLATFORM, parse_vrp_topology, vrp_replay_projection


class NoReads:
    async def request(self, *args, **kwargs):
        pytest.fail("catalog projection must not open capture bytes or use a client")


def fixture_session(catalog, attested):
    return CTBenchSession(
        NoReads(),
        CTBenchTopology("lab", frozenset(catalog), {}),
        dict(zip(catalog, catalog, strict=True)),
        LabSnapshot("config-lab", "state-lab"),
        999,
        catalog,
        legacy_q1_fixture=False,
        observed_platforms=dict.fromkeys(attested, PLATFORM),
    )


def test_capability_metadata_covers_the_same_authorized_bounded_catalog():
    commands = (
        "display memory",
        "display vrrp verbose",
        "display ip interface brief",
        *(f"display example-{i}" for i in range(32)),
    )
    catalog = {device: commands for device in ("LAB-A", "LAB-B", "LAB-DENIED")}
    replay = fixture_session(catalog, ("LAB-A", "LAB-DENIED"))
    projector = SimpleNamespace(
        probe_gw=SimpleNamespace(_adapter=replay),
        session=SimpleNamespace(
            case=SimpleNamespace(task=SimpleNamespace(can_read=lambda d: d != "LAB-DENIED")),
            inventory=SimpleNamespace(devices=frozenset(catalog)),
        ),
    )

    view = DiagnosisContextProjector.replay_commands(
        projector,
        tuple(reversed(catalog)),
        cli_allowed=True,
    )
    assert view["commands_by_device"] == {
        "LAB-A": list(commands[:32]),
        "LAB-B": list(commands[:32]),
    }
    assert view["omitted_commands_by_device"] == {"LAB-A": 3, "LAB-B": 3}
    projection = view["projection_by_device"]
    assert set(projection) == set(view["commands_by_device"])
    assert projection["LAB-A"] == {
        "default": "ARCHIVE_ONLY",
        "exceptions": {
            "display vrrp verbose": "STRUCTURE_ONLY_POSSIBLE",
            "display ip interface brief": "NORMALIZED_FACTS_POSSIBLE",
        },
    }
    assert projection["LAB-B"] == {"default": "UNATTESTED_PLATFORM", "exceptions": {}}
    assert view["omitted_devices"] == 0
    assert (
        DiagnosisContextProjector.replay_commands(
            projector,
            tuple(catalog),
            cli_allowed=False,
        )["projection_by_device"]
        == {}
    )
    with pytest.raises(ValueError, match="outside the replay catalog"):
        replay.replay_projection("LAB-A", "display unlisted")


def test_parser_availability_does_not_claim_capture_content():
    command = "display ip interface brief"
    assert vrp_replay_projection(PLATFORM, command) == "NORMALIZED_FACTS_POSSIBLE"
    assert parse_vrp_topology("LAB-A", command, b"") == ()
    assert parse_vrp_topology("LAB-A", command, b"unsupported output\n") == ()
    output = b"Interface IP Address/Mask Physical Protocol VPN\nGE1/0/19 192.0.2.3/24 up up --\n"
    [row] = parse_vrp_topology("LAB-A", command, output)
    assert row.object.identity["device"] == "LAB-A"
    assert row.attributes["reported_ip_prefix"] == "192.0.2.3/24"
    assert vrp_replay_projection(PLATFORM, "display vlan") == "STRUCTURE_ONLY_POSSIBLE"
    assert vrp_replay_projection(PLATFORM, "display current-configuration") == "ARCHIVE_ONLY"
    assert vrp_replay_projection(None, command) == "UNATTESTED_PLATFORM"
