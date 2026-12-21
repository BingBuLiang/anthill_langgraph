from pathlib import Path

import ctbench_to_lab as labtool
import provision_gns3 as prov


def _write(root: Path, device: str, filename: str, text: str) -> None:
    directory = root / device
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(text, encoding="utf-8")


def test_canon_port_aliases() -> None:
    assert labtool.canon_port("HundredGigE1/0/1") == labtool.canon_port("HGE1/0/1") == "hge1/0/1"
    assert (
        labtool.canon_port("GigabitEthernet1/0/1(10G)")
        == labtool.canon_port("GE1/0/1")
        == "ge1/0/1"
    )
    assert labtool.canon_port("Ethernet1/0/1") == labtool.canon_port("Eth1/0/1") == "eth1/0/1"
    assert labtool.canon_port("Port-channel2") == prov.canon_port("Po2") == "po2"
    assert labtool.canon_port("Eth-Trunk5") == prov.canon_port("Eth-Trunk5") == "po5"


def test_links_merge_description_config_and_lldp(tmp_path: Path) -> None:
    _write(tmp_path, "SW_A", "display_interface_description.txt",
           "Interface   PHY Protocol Description\n"
           "GE1/0/1     up  up       to_SW_B_GigabitEthernet1/0/2\n")
    _write(tmp_path, "SW_A", "display_current-configuration.txt",
           "sysname SW_A\ninterface GE1/0/1\n description to_SW_B_GigabitEthernet1/0/2\n#\n")
    _write(tmp_path, "SW_B", "display_current-configuration.txt",
           "sysname SW_B\ninterface GigabitEthernet1/0/2\n description to_SW_A_GE1/0/1\n#\n")
    _write(tmp_path, "SW_B", "display_lldp_neighbor_brief.txt",
           "Local Interface Exptime(s) Neighbor Interface Neighbor Device\n"
           "GigabitEthernet1/0/2 95 GE1/0/1 SW_A\n")
    _write(tmp_path, "PC1", "ip_addr.txt", "eth0 inet 10.0.0.2/24\n")
    inference = labtool.Inference(tmp_path)
    inference.classify()
    inference.parse_config_descriptions()
    inference.parse_interface_description_captures()
    inference.parse_lldp()
    lab = inference.to_lab(None)
    assert len(lab["nodes"]) == 3
    assert len(lab["links"]) == 1
    link = lab["links"][0]
    assert {"config_description", "interface_description", "lldp"} <= set(link["evidence"])
    endpoints = {link["a"]["device"]: link["a"]["port"], link["b"]["device"]: link["b"]["port"]}
    assert endpoints == {"SW_A": "GE1/0/1", "SW_B": "GigabitEthernet1/0/2"}


def test_lldp_chassis_resolution_and_subset(tmp_path: Path) -> None:
    _write(tmp_path, "Core", "display_lldp_neighbor.txt",
           "GE1/0/3 has 1 neighbor(s):\n"
           "Chassis ID                         :38aa-0011-1200\n"
           "Port ID                            :HundredGigE1/0/1\n"
           "System name                        :AGG\n"
           "Port description                   :to_Core_GE1/0/3\n")
    _write(tmp_path, "AGG", "display_lldp_neighbor-information.txt",
           "LLDP neighbor-information of port 2[HundredGigE1/0/1]:\n"
           " ChassisID/subtype   : 38bb-0011-1200/MAC address\n"
           " PortID/subtype      : GE1/0/3/Interface name\n")
    _write(tmp_path, "AGG", "display_current-configuration.txt",
           "sysname AGG\ninterface HundredGigE1/0/1\n description to_Core_GE1/0/3\n#\n")
    _write(tmp_path, "Core", "display_current-configuration.txt",
           "sysname Core\ninterface GE1/0/3\n description to_AGG_HundredGigE1/0/1\n#\n")
    _write(tmp_path, "PC9", "ip_addr.txt", "eth0 inet 10.0.0.9/24\n")
    inference = labtool.Inference(tmp_path)
    inference.classify()
    inference.parse_config_descriptions()
    inference.parse_interface_description_captures()
    inference.parse_lldp()
    everything = inference.to_lab(None)
    assert len(everything["links"]) == 1
    assert everything["issues"] == []
    subset = inference.to_lab(["Core"])
    assert [node["name"] for node in subset["nodes"]] == ["Core"]
    assert subset["links"] == []


def test_provision_plan_uses_placeholders(tmp_path: Path) -> None:
    lab = {
        "nodes": [
            {"name": "Host1", "platform": "linux", "kind": "host"},
            {"name": "SW1", "platform": "huawei-vrp", "kind": "switch"},
        ],
        "links": [
            {"a": {"device": "Host1", "port": "eth0"},
             "b": {"device": "SW1", "port": "GE1/0/1"}, "evidence": ["config_description"]},
        ],
    }
    plan = prov.build_plan(lab, "demo")
    placeholders = {item["name"]: item["placeholder_template"] for item in plan["nodes"]}
    assert placeholders == {"Host1": "VPCS", "SW1": "Ethernet switch"}
    assert plan["used_ports"] == {"Host1": ["eth0"], "SW1": ["GE1/0/1"]}
    assert plan["links"][0]["a"] == "Host1:eth0"
    switch_node = {
        "name": "SW1", "node_type": "ethernet_switch",
        "ports": [{"name": "GE1/0/1", "adapter_number": 0, "port_number": 0}],
    }
    assert prov._resolve_endpoint(switch_node, "GE1/0/1", 0) == (0, 0)
    host_node = {
        "name": "Host1", "node_type": "vpcs",
        "ports": [{"name": "Ethernet0", "adapter_number": 0, "port_number": 0}],
    }
    assert prov._resolve_endpoint(host_node, "eth0", 0) == (0, 0)
