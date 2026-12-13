"""Cross-vendor references stay advisory on the production wire."""

from test_p2_material_visibility import READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.contracts.enums import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillSessionState
from anthill.network.capabilities import CapabilityRegistry

SKILL = "diagnostic.configuration_observation"


def test_all_migrated_vendor_examples_are_loadable():
    sections = {
        "configuration_observation": ("config-cli",),
        "device_health": ("health-cli",),
        "l2_adjacency": ("lldp-cli", "vlan-cli"),
        "interface_address": ("interface-cli", "ip-interface-cli"),
        "link_aggregation": ("aggregation-cli",),
        "mac_learning": ("mac-cli",),
        "stp": ("stp-cli",),
        "arp_nd": ("neighbor-cli",),
        "routing": ("routing-cli",),
        "ospf": ("ospf-cli",),
        "bgp": ("bgp-cli",),
        "vrrp": ("vrrp-cli",),
        "bfd": ("bfd-cli",),
        "dhcp": ("dhcp-cli",),
        "vxlan": ("vxlan-cli",),
        "srv6": ("srv6-cli",),
    }
    sources = {name: 0 for name in ("infra_maintenance", "l2_link", "l3_route", "adv_tunnel")}
    for topic, refs in sections.items():
        for section in refs:
            state = SkillSessionState(DEFAULT_SKILL_REGISTRY)
            result = state.load(f"diagnostic.{topic}", section)
            assert result.status == "LOADED"
            [item] = state.slices()[0]
            assert item.applicability_status == "PLATFORM_AGNOSTIC"
            assert not item.truncated
            assert all(vendor in item.content for vendor in ("Huawei", "Cisco", "H3C"))
            assert "LIST_COMMANDS" in item.content
            assert "http://" not in item.content and "requests.post" not in item.content
            [source] = [name for name in sources if f"skills/{name}/SKILL.md" in item.content]
            sources[source] += sum(
                line.startswith("| ") and "`" in line for line in item.content.splitlines()
            )
    assert sources == {"infra_maintenance": 5, "l2_link": 7, "l3_route": 13, "adv_tunnel": 9}



async def test_configuration_reference_reaches_wire_without_authorizing_cli(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "cross-vendor.db")
    replay = Replay()
    turns = []

    def respond(ctx):
        turns.append(ctx)
        match len(turns):
            case 1:
                return [("load_skill", {"skill_id": SKILL, "section": "config-cli"})]
            case 2:
                [loaded] = ctx["workbench"]["feedback"]
                assert loaded["result"]["status"] == "LOADED"
                assert "display current-configuration" in str(loaded["result"])
                assert "show running-config" in str(loaded["result"])
                return [("read_cli", {
                    "device": "EXAMPLE", "command": "show running-config",
                    "purpose": "Examples do not confer read authority.",
                })]
            case 3:
                [denied] = ctx["workbench"]["feedback"]
                assert denied["outcome"] == "REJECTED"
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=replay.environment(), host_policy=READ_POLICY,
        capabilities=CapabilityRegistry(()),
    )
    assert replay.reads == 0 and len(turns) >= 3
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert not tx.observations(CASE)
