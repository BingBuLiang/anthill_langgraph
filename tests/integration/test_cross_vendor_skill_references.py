"""Cross-vendor references remain advisory and are merged into complete skill guidance."""

from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillService


def test_all_migrated_vendor_examples_are_loadable():
    topics = (
        "configuration_observation", "device_health", "l2_adjacency", "interface_address",
        "link_aggregation", "mac_learning", "stp", "arp_nd", "routing", "ospf", "bgp",
        "vrrp", "bfd", "dhcp", "vxlan", "srv6",
    )
    sources = {name: 0 for name in ("infra_maintenance", "l2_link", "l3_route", "adv_tunnel")}
    service = SkillService(DEFAULT_SKILL_REGISTRY)
    for topic in topics:
        item = service.get(f"diagnostic.{topic}")
        assert item is not None and item.skill_id == f"diagnostic.{topic}"
        assert "content_digest" not in item.__dataclass_fields__
        assert all(vendor in item.content for vendor in ("Huawei", "Cisco", "H3C"))
        assert "list_commands" in item.content
        assert "http://" not in item.content and "requests.post" not in item.content
        for chunk in item.content.split("\n\n---\n\n")[1:]:
            matches = [name for name in sources if f"skills/{name}/SKILL.md" in chunk]
            if not matches:
                continue
            [source] = matches
            sources[source] += sum(
                line.startswith("| ") and "`" in line for line in chunk.splitlines()
            )
    assert sources == {"infra_maintenance": 5, "l2_link": 7, "l3_route": 13, "adv_tunnel": 9}
