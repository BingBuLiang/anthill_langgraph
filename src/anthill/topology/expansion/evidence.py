"""Correlate observed L2 evidence with a routed hop, without choosing or pruning routes."""

import re
from collections import defaultdict
from collections.abc import Iterable

from .inputs import CliOutput, parse_gap, snapshot
from .neighbors import (
    FDB_COMMANDS,
    Learning,
    Neighbor,
    arp_scope,
    learnings,
    mac_address,
    neighbors,
)
from .protocols import interface_scopes, scoped_vrrp_groups


class ForwardingEvidence:
    """Indexes for a single snapshot. A learning on another switch is not a local egress."""

    def __init__(self, outputs: Iterable[CliOutput], *, gaps=None):
        self.arp: dict[tuple[str, str, str], list[Neighbor]] = defaultdict(list)
        self.fdb: dict[tuple[str, int, str], list[Learning]] = defaultdict(list)
        self._tables = defaultdict(set)
        self._mac_tables = defaultdict(set)
        self._masters = defaultdict(list)
        outputs = tuple(snapshot(outputs))
        scope = interface_scopes(outputs)
        for output in outputs:
            # Validate the whole capture (including trailer counts) before indexing any row.
            try:
                arp = list(neighbors(output))
                mac = list(learnings(output))
                groups = (
                    list(scoped_vrrp_groups(output, scope))
                    if output.command == "display vrrp verbose"
                    else []
                )
                for *_, vm, _vrf in groups:
                    if vm:
                        mac_address(vm[0])
            except ValueError:
                if gaps is None:
                    raise
                component = (
                    "mac"
                    if output.command in FDB_COMMANDS
                    else "vrrp"
                    if output.command == "display vrrp verbose"
                    else "arp"
                )
                gaps.append(parse_gap(output, component, "unusable_table"))
                continue
            if output.command in {"display arp", "display arp all", "show ip arp"}:
                self._tables[output.device, arp_scope(output), ""].add(output.observation_id)
            elif output.command.startswith("ip neigh"):
                dev = re.search(r"\bdev (\S+)", output.command)
                key = output.device, output.vrf, dev[1] if dev else ""
                self._tables[key].add(output.observation_id)
            for entry in arp:
                self.arp[entry.device, entry.vrf, entry.ip].append(entry)
                self._tables[entry.device, entry.vrf, entry.interface].add(entry.ref[0])
            if output.command in FDB_COMMANDS:
                self._mac_tables[output.device].add(output.observation_id)
            for row in mac:
                self.fdb[row.device, row.vlan, row.mac].append(row)
            if output.command == "display vrrp verbose":
                for name, _, ip, role, refs, vm, vrf in groups:
                    if vrf is not None and role.lower() == "master":
                        self._masters[vrf, ip].append((output.device, name, refs, vm))

    def lookup(self, device: str, vrf: str, via: str, interface: str) -> dict:
        """Only associate a MAC with learning on the same device and SVI VLAN."""
        tables = self._tables.get((device, vrf, ""), set()) | self._tables.get(
            (device, vrf, interface), set()
        )
        rows = self.arp.get((device, vrf, via), [])
        local = [r for r in rows if r.interface == interface]
        macs = {r.mac for r in local if r.mac and r.state not in {"failed", "incomplete"}}
        mac = next(iter(macs)) if len(macs) == 1 else None
        if not local:
            status = "other_interface" if rows else "not_seen" if tables else "not_collected"
        elif not macs:
            status = "unresolved"
        elif len(macs) > 1 or any(
            r.mac != mac or r.state in {"failed", "incomplete"} for r in local
        ):
            status = "conflict"
        else:
            status = "observed"

        refs = {r.ref for r in rows}
        ports = set()
        fdb = None
        mac_tables = self._mac_tables.get(device, set())
        if svi := re.fullmatch(r"Vlan(?:if)?(\d+)", interface, re.I):
            if mac and status == "observed":
                for item in self.fdb.get((device, int(svi[1]), mac), ()):
                    ports.add(item.interface)
                    refs.add(item.ref)
                if not ports:
                    fdb = "not_seen" if mac_tables else "not_collected"
                else:
                    fdb = "observed" if len(ports) == 1 else "ambiguous"
        return dict(
            neighbor=status,
            mac=mac,
            states=sorted({r.state for r in local}),
            learned_ports=sorted(ports),
            fdb=fdb,
            mac_observations=sorted(mac_tables) if fdb else [],
            observations=sorted(tables),
            refs=sorted(refs),
        )

    def check(self, device: str, peer: str, edge: dict, vrf: str) -> dict:
        via = edge["via"]
        result = self.lookup(device, vrf, via, edge["interface"])
        refs = set(result["refs"])
        mac = result["mac"]
        vrrp = None
        masters = self._masters.get((vrf, via), [])
        if masters:
            vrrp = "unverified"
            for owner, name, group_refs, vm in masters:
                refs.update(group_refs)
                if len(masters) != 1 or (owner, name) != (peer, edge["peer_interface"]):
                    vrrp = "conflict"
                elif vm and mac and result["neighbor"] == "observed":
                    refs.add(vm[1])
                    vrrp = "match" if mac_address(vm[0]) == mac else "conflict"

        return dict(result, vrrp=vrrp, refs=sorted(refs))
