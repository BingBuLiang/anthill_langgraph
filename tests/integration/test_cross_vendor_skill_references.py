"""Cross-vendor references stay advisory on the production wire."""

from hashlib import sha256


from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY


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
            item = DEFAULT_SKILL_REGISTRY.load(f"diagnostic.{topic}", section)
            assert item.status == "LOADED"
            assert item.applicability_status == "PLATFORM_AGNOSTIC"
            assert item.content_digest == sha256(item.content.encode()).hexdigest()
            assert all(vendor in item.content for vendor in ("Huawei", "Cisco", "H3C"))
            assert "list_commands" in item.content
            assert "http://" not in item.content and "requests.post" not in item.content
            [source] = [name for name in sources if f"skills/{name}/SKILL.md" in item.content]
            sources[source] += sum(
                line.startswith("| ") and "`" in line for line in item.content.splitlines()
            )
    assert sources == {"infra_maintenance": 5, "l2_link": 7, "l3_route": 13, "adv_tunnel": 9}
