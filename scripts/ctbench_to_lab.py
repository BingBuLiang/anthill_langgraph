"""Infer a GNS3 provisioning lab document from static CTBench captures.

This script is offline: it reads ``CTBench_question/<n>/<device>/*.txt`` and
produces ``lab.json`` (nodes, links, evidence and unresolved items). It never
contacts GNS3 and never changes the captures.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# A small, connected subset that exercises every device family in q37.
DEFAULT_SUBSET: tuple[str, ...] = (
    "Core_SW_01",
    "Core_SW_02",
    "AGG_SW_01",
    "HQ_MKT_AP01",
    "HQ_MKT_PC01",
    "HQ_MKT_Client01",
    "FW_01",
    "BJHQ_CSR1000V_GW_01",
    "ChinaUnicom_SW",
    "GoogleWebServer01",
    "PE1",
    "PE2",
)

_PORT_SUFFIX = re.compile(r"\([^)]*\)\s*$")
_PORT_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^hundredgig(?:abit)?e(?:thernet)?|^hge(?=\d)"), "hge"),
    (re.compile(r"^gigabitethernet|^ge(?=\d)|^gi(?=\d)"), "ge"),
    (re.compile(r"^ethernet|^eth(?=\d)"), "eth"),
    (re.compile(r"^eth-?trunk|^port-?channel|^po(?=\d)"), "po"),
)


def canon_port(port: str) -> str:
    value = _PORT_SUFFIX.sub("", port.strip()).lower().replace(" ", "")
    for pattern, replacement in _PORT_ALIASES:
        if pattern.match(value):
            value = replacement + value[pattern.match(value).end():]  # type: ignore[union-attr]
            break
    return value


def display_port(port: str) -> str:
    return _PORT_SUFFIX.sub("", port.strip())


@dataclass
class Endpoint:
    device: str
    port: str

    def as_dict(self) -> dict[str, str]:
        return {"device": self.device, "port": self.port}


@dataclass
class Link:
    endpoints: dict[str, Endpoint] = field(default_factory=dict)
    evidence: set[str] = field(default_factory=set)
    details: set[str] = field(default_factory=set)

    @property
    def key(self) -> tuple:
        return tuple(sorted((dev, canon_port(ep.port)) for dev, ep in self.endpoints.items()))


class Inference:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.devices = sorted(d.name for d in root.iterdir() if d.is_dir())
        self.names = {name.lower(): name for name in self.devices}
        self.links: dict[tuple, Link] = {}
        self.issues: list[dict[str, str]] = []
        self.chassis: dict[str, str] = {}  # normalized chassis MAC -> device name
        self.nodes: dict[str, dict[str, object]] = {}
        self.config_files: dict[str, str] = {}

    # ------------------------------------------------------------------ nodes
    def classify(self) -> None:
        for name in self.devices:
            directory = self.root / name
            files = {p.name for p in directory.iterdir() if p.is_file()}
            if "display_current-configuration.txt" in files:
                vendor, platform = "huawei", "huawei-vrp"
                config = "display_current-configuration.txt"
                kind = self._huawei_kind(name, (directory / config).read_text(
                    encoding="utf-8", errors="replace"))
            elif "show_running-config.txt" in files:
                text = (directory / "show_running-config.txt").read_text(
                    encoding="utf-8", errors="replace")
                if "show lldp neighbors" in files and "show_port-channel_summary.txt" in files:
                    vendor, platform = "cisco", "cisco-nxos"
                else:
                    vendor, platform = "cisco", "cisco-iosxe"
                config = "show_running-config.txt"
                kind = "firewall" if "asa" in text.lower()[:2000] else (
                    "switch" if re.search(r"^\s*switchport\s", text, re.M) and
                    not re.search(r"^\s*ip routing\s*$", text, re.M) else "router")
            elif "ip_addr.txt" in files:
                vendor, platform, config, kind = "linux", "linux", "", "host"
            else:
                vendor, platform, config, kind = "unknown", "unknown", "", "unknown"
            if config:
                self.config_files[name] = config
            self.nodes[name] = {
                "name": name,
                "vendor": vendor,
                "platform": platform,
                "kind": kind,
                "config": str(Path(self.root.name) / name / config) if config else None,
            }
        self._learn_models()

    @staticmethod
    def _huawei_kind(name: str, text: str) -> str:
        head = text[:4000].lower()
        upper_name = name.upper()
        if "usg" in head or "firewall" in upper_name or upper_name.startswith("FW"):
            return "firewall"
        if re.search(r"_AP\d*$", upper_name) or "wlan" in head or "ap-id" in head:
            return "access_point"
        switch_names = ("_SW", "-SW", "_SW_01", "_SW_02", "_SW_03", "_SW_04")
        if (
            "ce12800" in head or "s5720" in head or "switch" in head
            or upper_name.endswith(switch_names) or "_SW" in upper_name
            or upper_name.startswith("AGG_SW")
        ):
            return "switch"
        if upper_name.endswith(("_AR", "_CORE")) or upper_name in {"SH_CORE", "SZ_CORE"}:
            return "switch" if upper_name.endswith("_CORE") else "router"
        if upper_name.startswith("PE"):
            return "router"
        if "bgp" in head or "ospf" in head or "ip route-static" in text.lower():
            return "router"
        if "server" in upper_name.lower() or "ftp" in upper_name.lower():
            return "router"  # VRP-based DHCP/FTP service nodes
        return "switch"

    def _learn_models(self) -> None:
        """Extract vendor/model hints from verbose LLDP System description lines."""
        model_re = re.compile(r"(HUAWEI\s+[A-Z0-9-]+|Cisco\s+\S+(?:\s+\S+)?)")
        for name in self.devices:
            path = self.root / name / "display_lldp_neighbor.txt"
            if not path.exists():
                path = self.root / name / "display_lldp_neighbor_verbose.txt"
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            current_system = None
            for line in text.splitlines():
                sys_m = re.match(r"\s*System name\s*:\s*(\S+)", line)
                if sys_m:
                    current_system = self.names.get(sys_m.group(1).lower(), sys_m.group(1))
                    continue
                if current_system:
                    model_m = model_re.search(line)
                    if model_m and model_m.group(1).upper().startswith("HUAWEI"):
                        self.nodes.get(current_system, {})["model_hint"] = model_m.group(1)
        # Learn chassis ID -> device from verbose LLDP blocks.
        for name in self.devices:
            for fname in ("display_lldp_neighbor.txt", "display_lldp_neighbor_verbose.txt"):
                path = self.root / name / fname
                if not path.exists():
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                blocks = re.split(r"\n(?=\s*\S+\s+has\s+\d+\s+neighbor)", text)
                for block in blocks:
                    sys_m = re.search(r"System name\s*:\s*(\S+)", block)
                    ch_m = re.search(r"Chassis ID\s*:\s*(\S+)", block)
                    if sys_m and ch_m:
                        peer = self.names.get(sys_m.group(1).lower())
                        if peer:
                            self.chassis[self._mac(ch_m.group(1))] = peer

    @staticmethod
    def _mac(value: str) -> str:
        return re.sub(r"[^0-9a-f]", "", value.lower())

    # ------------------------------------------------------------------ links
    def _resolve_peer(self, description: str) -> tuple[str, str] | None:
        text = description.strip()
        while text.lower().startswith("to_to_"):
            text = text[3:]
        if not text.startswith("to_"):
            return None
        rest = text[3:]
        for name in sorted(self.devices, key=len, reverse=True):
            low_rest = rest.lower()
            if low_rest == name.lower():
                return name, ""
            for sep in ("_", "-"):
                if low_rest.startswith(name.lower() + sep):
                    return name, rest[len(name) + 1:]
        # tolerate hyphen/underscore differences between names and labels
        flat = {re.sub(r"[-_]", "", n.lower()): n for n in self.devices}
        cut = re.split(r"[_/-]", rest, maxsplit=1)[0]
        peer = flat.get(re.sub(r"[-_]", "", cut.lower()))
        if peer:
            remainder = rest[len(cut):].lstrip("_-")
            return peer, remainder
        return None

    def _add_link(self, a: str, a_port: str, b: str, b_port: str, source: str, detail: str) -> None:
        if a == b:
            self.issues.append({
                "kind": "self_neighbor", "device": a, "port": a_port, "detail": detail,
            })
            return
        if not a_port or not b_port:
            self.issues.append({
                "kind": "incomplete_link", "device": a, "port": a_port,
                "peer": b, "peer_port": b_port, "detail": detail,
            })
            return
        endpoints = {a: Endpoint(a, display_port(a_port)), b: Endpoint(b, display_port(b_port))}
        key = tuple(sorted((dev, canon_port(ep.port)) for dev, ep in endpoints.items()))
        link = self.links.get(key)
        if link is None:
            link = Link(endpoints=endpoints)
            self.links[key] = link
        link.evidence.add(source)
        link.details.add(detail)

    def _from_description(self, device: str, port: str, desc: str, source: str) -> None:
        parsed = self._resolve_peer(desc)
        if parsed is None:
            if desc.strip().startswith("to_"):
                self.issues.append({
                    "kind": "unresolved_description", "device": device, "port": port,
                    "description": desc.strip(),
                })
            return
        peer, peer_port = parsed
        if not peer_port:
            self.issues.append({
                "kind": "description_without_peer_port", "device": device,
                "port": port, "peer": peer, "description": desc.strip(),
            })
            return
        self._add_link(device, port, peer, peer_port, source, f"{device} {port}: {desc.strip()}")

    # Huawei / Cisco running-config interface descriptions
    def parse_config_descriptions(self) -> None:
        for name, filename in self.config_files.items():
            path = self.root / name / filename
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            current = None
            for line in text.splitlines():
                m = re.match(r"^\s*interface\s+(\S+)\s*$", line)
                if m:
                    current = m.group(1)
                    continue
                dm = re.match(r"^\s+description\s+(.+?)\s*$", line)
                if dm and current:
                    self._from_description(name, current, dm.group(1), "config_description")

    @staticmethod
    def _huawei_interface_descriptions(text: str) -> dict[str, str]:
        rows: dict[str, str] = {}
        current: str | None = None
        for line in text.splitlines():
            m = re.match(
                r"^(\S+)\s+(?:up\*?|\*?down|\^down|up\(s\)|up\(d\)|down\(s\))\s+"
                r"(?:up|down|\*?down)\s*(.*)$", line,
            )
            if m and m.group(1) not in {"Interface", "PHY:"} and not line.startswith(" "):
                current = m.group(1)
                rows[current] = m.group(2).strip()
            elif current and line.startswith(" ") and line.strip() and "Interface" not in line:
                rows[current] = (rows[current] + line.strip())
        return rows

    @staticmethod
    def _cisco_ios_descriptions(text: str) -> dict[str, str]:
        rows: dict[str, str] = {}
        for line in text.splitlines():
            m = re.match(r"^\s*(\S+)\s+(?:up|down|admin down)\s+(?:up|down)\s*(.*)$", line)
            if m and m.group(1) != "Interface":
                rows[m.group(1)] = m.group(2).strip()
        return rows

    @staticmethod
    def _cisco_nxos_descriptions(text: str) -> dict[str, str]:
        rows: dict[str, str] = {}
        in_table = False
        for line in text.splitlines():
            if line.startswith("Port") and "Description" in line:
                in_table = True
                continue
            if in_table:
                m = re.match(r"^\s*(\S+)\s+\S+\s+\S+\s+(.*)$", line)
                if m:
                    rows[m.group(1)] = m.group(2).strip()
        return rows

    def parse_interface_description_captures(self) -> None:
        for name in self.devices:
            directory = self.root / name
            huawei = directory / "display_interface_description.txt"
            if huawei.exists():
                text = huawei.read_text(encoding="utf-8", errors="replace")
                if text.strip():
                    for port, desc in self._huawei_interface_descriptions(text).items():
                        self._from_description(name, port, desc, "interface_description")
                continue
            cisco = directory / "show_interface_description.txt"
            if cisco.exists():
                text = cisco.read_text(encoding="utf-8", errors="replace")
                rows = (self._cisco_nxos_descriptions(text) if "mgmt0" in text and "----" in text
                        else self._cisco_ios_descriptions(text))
                for port, desc in rows.items():
                    self._from_description(name, port, desc, "interface_description")

    # LLDP captures
    def parse_lldp(self) -> None:
        for name in self.devices:
            directory = self.root / name
            brief = directory / "display_lldp_neighbor_brief.txt"
            if brief.exists():
                self._parse_huawei_brief(name, brief.read_text(encoding="utf-8", errors="replace"))
            for fname in ("display_lldp_neighbor.txt", "display_lldp_neighbor_verbose.txt"):
                path = directory / fname
                if path.exists():
                    self._parse_huawei_verbose(
                        name, path.read_text(encoding="utf-8", errors="replace"),
                    )
            info = directory / "display_lldp_neighbor-information.txt"
            if info.exists():
                self._parse_huawei_info(name, info.read_text(encoding="utf-8", errors="replace"))
            cisco = directory / "show_lldp_neighbors.txt"
            if cisco.exists():
                self._parse_cisco_lldp(name, cisco.read_text(encoding="utf-8", errors="replace"))

    def _parse_huawei_brief(self, device: str, text: str) -> None:
        lines = [line.rstrip() for line in text.splitlines()]
        # Table form: Local Interface, Exptime, Neighbor Interface, Neighbor Device
        table_a = any("Local Interface" in line and "Neighbor Device" in line for line in lines)
        # Table form: Local Intf, Neighbor Dev, Neighbor Intf, Exptime (sec)
        table_b = any("Local Intf" in line and "Neighbor Dev" in line for line in lines)
        # Detailed form: "Interface X has N Neighbors:" + ChassisId/PortId blocks
        detailed = any(
            "has" in line and "Neighbors" in line and line.startswith("Interface ")
            for line in lines
        )
        if table_a or table_b:
            for line in lines:
                if not line.strip() or set(line.strip()) <= {"-", " "} or "Local" in line:
                    continue
                tokens = line.split()
                if table_a and len(tokens) == 4:
                    local, exptime, peer_port, peer = tokens
                elif table_b and len(tokens) == 4 and tokens[3].isdigit():
                    local, peer, peer_port, _ = tokens
                else:
                    continue
                peer_name = self.names.get(peer.lower())
                if peer_name:
                    self._add_link(device, local, peer_name, peer_port, "lldp",
                                   f"{device} LLDP {local} <-> {peer} {peer_port}")
                else:
                    self.issues.append({
                        "kind": "unknown_lldp_peer", "device": device, "port": local,
                        "peer": peer, "peer_port": peer_port,
                    })
        elif detailed:
            current_local = None
            chassis = None
            peer_port = None
            for line in lines:
                local_m = re.match(r"^Interface\s+(\S+)\s+has\s+\d+\s+Neighbors", line)
                if local_m:
                    self._flush_detailed_lldp(device, current_local, chassis, peer_port)
                    current_local, chassis, peer_port = local_m.group(1), None, None
                    continue
                ch_m = re.search(r"Chass?isId\s*:\s*(\S+)", line)
                if ch_m:
                    chassis = ch_m.group(1)
                port_m = re.search(r"^\s*PortId\s*:\s*(\S+)", line)
                if port_m:
                    peer_port = port_m.group(1)
            self._flush_detailed_lldp(device, current_local, chassis, peer_port)

    def _flush_detailed_lldp(self, device: str, local: str | None,
                             chassis: str | None, peer_port: str | None) -> None:
        if not local or not chassis or not peer_port:
            return
        peer = self.chassis.get(self._mac(chassis))
        if peer:
            self._add_link(device, local, peer, peer_port, "lldp",
                           f"{device} LLDP {local} <-> {peer} {peer_port}")
        else:
            self.issues.append({
                "kind": "unresolved_lldp_chassis", "device": device, "port": local,
                "chassis": chassis, "peer_port": peer_port,
            })

    def _parse_huawei_verbose(self, device: str, text: str) -> None:
        state: dict[str, str | None] = {"local": None, "peer": None, "port": None, "chassis": None}

        def flush() -> None:
            local, peer, peer_port, chassis = (
                state["local"], state["peer"], state["port"], state["chassis"],
            )
            if chassis and peer:
                self.chassis[self._mac(chassis)] = peer
            if local and peer and peer_port:
                self._add_link(device, local, peer, peer_port, "lldp",
                               f"{device} LLDP {local} <-> {peer} {peer_port}")
            state.update(local=None, peer=None, port=None, chassis=None)

        for line in text.splitlines():
            local_m = re.match(r"^(\S+)\s+has\s+\d+\s+neighbor", line)
            if local_m:
                flush()
                state["local"] = local_m.group(1)
                continue
            sys_m = re.match(r"\s*System name\s*:\s*(\S+)", line)
            if sys_m:
                state["peer"] = self.names.get(sys_m.group(1).lower())
                continue
            port_m = re.match(r"\s*Port ID\s*:\s*(\S+)", line)
            if port_m:
                state["port"] = port_m.group(1)
                continue
            ch_m = re.search(r"Chassis ID\s*:\s*(\S+)", line)
            if ch_m:
                state["chassis"] = ch_m.group(1)
        flush()

    def _parse_huawei_info(self, device: str, text: str) -> None:
        local = None
        chassis = None
        peer_port = None

        def flush() -> None:
            nonlocal local, chassis, peer_port
            if local and chassis and peer_port:
                peer = self.chassis.get(self._mac(chassis))
                if peer:
                    self._add_link(device, local, peer, peer_port, "lldp",
                                   f"{device} LLDP {local} <-> {peer} {peer_port}")
                else:
                    self.issues.append({
                        "kind": "unresolved_lldp_chassis", "device": device, "port": local,
                        "chassis": chassis, "peer_port": peer_port,
                    })
            local, chassis, peer_port = None, None, None

        for line in text.splitlines():
            header = re.search(r"LLDP neighbor-information of port \d+\[([^\]]+)\]", line)
            if header:
                flush()
                local = header.group(1)
                continue
            value = line.split(":", 1)[1].strip() if ":" in line else ""
            if "ChassisID/subtype" in line and "/" in value:
                chassis = value.rsplit("/", 1)[0].strip()
            elif "PortID/subtype" in line and "/" in value:
                peer_port = value.rsplit("/", 1)[0].strip()
        flush()

    def _parse_cisco_lldp(self, device: str, text: str) -> None:
        for line in text.splitlines():
            tokens = line.split()
            if len(tokens) != 5 or tokens[2] != "120" and tokens[2] != "110":
                if len(tokens) < 5 or tokens[0] in {"Device", "Capability", "Total"}:
                    continue
            if len(tokens) != 5 or not tokens[2].isdigit():
                continue
            peer, local, hold, capability, peer_port = tokens
            peer_name = self.names.get(peer.lower())
            if not peer_name:
                continue
            self._add_link(device, local, peer_name, peer_port, "lldp",
                           f"{device} LLDP {local} <-> {peer} {peer_port}")

    # ------------------------------------------------------------------ result
    def to_lab(self, selected: list[str] | None) -> dict[str, object]:
        chosen = list(selected or self.devices)
        unknown = [name for name in chosen if name not in self.nodes]
        if unknown:
            raise ValueError(f"Unknown devices: {', '.join(unknown)}")
        chosen_set = set(chosen)
        links = []
        for link in self.links.values():
            if all(dev in chosen_set for dev in link.endpoints):
                a_name, b_name = sorted(link.endpoints)
                links.append({
                    "a": link.endpoints[a_name].as_dict(),
                    "b": link.endpoints[b_name].as_dict(),
                    "evidence": sorted(link.evidence),
                    "details": sorted(link.details),
                })
        links.sort(key=lambda item: (item["a"]["device"], item["b"]["device"], item["a"]["port"]))
        covered_ports = {
            (endpoint["device"], canon_port(endpoint["port"]))
            for link in links for endpoint in (link["a"], link["b"])
        }
        issues: list[dict[str, str]] = []
        seen_issues: set[tuple] = set()
        for item in self.issues:
            if item.get("device") not in chosen_set:
                continue
            if item["kind"] == "unresolved_lldp_chassis" and (
                item["device"], canon_port(item["port"])
            ) in covered_ports:
                continue  # the same link was independently confirmed by another capture
            key = tuple(sorted(item.items()))
            if key in seen_issues:
                continue
            seen_issues.add(key)
            issues.append(item)
        return {
            "source": str(self.root),
            "question": self.root.name,
            "nodes": [self.nodes[name] for name in chosen],
            "links": links,
            "issues": issues,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "capture_dir", type=Path,
        help="CTBench question directory, e.g. CTBench_question/37",
    )
    parser.add_argument("--output", type=Path, default=Path("lab.json"))
    parser.add_argument("--all", action="store_true", help="Include every device directory")
    parser.add_argument("--devices", help="Comma-separated device names (default: curated subset)")
    args = parser.parse_args(argv)
    try:
        root = args.capture_dir.resolve()
        inference = Inference(root)
        inference.classify()
        inference.parse_config_descriptions()
        inference.parse_interface_description_captures()
        inference.parse_lldp()
        if args.all:
            selected = None
        elif args.devices:
            selected = [item.strip() for item in args.devices.split(",") if item.strip()]
        else:
            selected = [name for name in DEFAULT_SUBSET if name in inference.nodes]
        lab = inference.to_lab(selected)
        args.output.write_text(
            json.dumps(lab, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        linked = {e["device"] for link in lab["links"] for e in (link["a"], link["b"])}
        print(json.dumps({
            "output": str(args.output.resolve()),
            "nodes": len(lab["nodes"]),
            "links": len(lab["links"]),
            "isolated": sorted(n["name"] for n in lab["nodes"] if n["name"] not in linked),
            "issues": len(lab["issues"]),
        }, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(f"ctbench_to_lab: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
