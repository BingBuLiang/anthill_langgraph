"""Read-only logical views. Derived rows never acquire physical entity IDs or citation pins."""

from functools import cached_property
from itertools import groupby, islice

import networkx as nx

from anthill.topology.expansion import (
    PathExplorer,
    functional_graph,
    lldp_links,
    vlan_graph,
)
from anthill.topology.expansion.inputs import snapshot
from anthill.topology.expansion.layer2 import Link
from anthill.topology.versions import topology_version


def input_version(rows, devices=None):
    inputs = [(o.device, o.command, o.observation_id) for o in rows]
    return topology_version(inputs if devices is None else [inputs, sorted(devices)])


def _observation_refs(refs):
    """One read_observation argument per capture, preserving gaps between lines."""
    result = []
    for oid, lines in groupby(sorted(set(refs)), key=lambda ref: ref[0]):
        ranges = []
        for _, line in lines:
            if ranges and line == ranges[-1][1] + 1:
                ranges[-1][1] = line
            else:
                ranges.append([line, line])
        result.append(
            dict(observation_id=oid, line_range=ranges[0] if len(ranges) == 1 else ranges)
        )
    return result


def format_logical_refs(value):
    """Format logical rows and nested path evidence without mutating cached graph data."""
    if isinstance(value, list):
        return [format_logical_refs(row) for row in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in {"refs", "target_refs", "mention_refs"} and isinstance(item, (tuple, list)):
            result[key.removesuffix("refs") + "observation_refs"] = _observation_refs(item)
        else:
            result[key] = format_logical_refs(item)
    return result


class LogicalTopology:
    def __init__(self, outputs, gaps, *, gaps_by_device=None):
        original = tuple(outputs)
        self.conflicts = []
        valid = set(snapshot(original, gaps=self.conflicts))
        self.outputs = tuple(o for o in original if o in valid)
        self.gaps = gaps
        self.gaps_by_device = gaps_by_device or {}
        self._vlans = {}
        self.inputs = original
        self.version = input_version(original)

    @cached_property
    def paths(self):
        return PathExplorer(self.outputs, gaps=self.conflicts)

    @cached_property
    def functions(self):
        return functional_graph(self.outputs)

    @cached_property
    def links(self):
        devices = {o.device for o in self.outputs}
        names = {d.casefold(): d for d in devices}
        for d in devices:
            if names[d.casefold()] != d:
                raise ValueError("Ambiguous inventory alias")
        return tuple(
            Link(link.left, (names[link.right[0].casefold()], link.right[1]), link.ref)
            for link in lldp_links(self.outputs)
            if link.right[0].casefold() in names and names[link.right[0].casefold()] != link.left[0]
        )

    def vlan(self, vlan):
        # Supply normalized links once. The parser also discovers links from its inputs.
        if vlan not in self._vlans:
            self._vlans[vlan] = vlan_graph(
                [o for o in self.outputs if "lldp" not in o.command], vlan, self.links
            )
        return self._vlans[vlan]

    def for_devices(self, devices):
        return LogicalSelection(self, None if devices is None else frozenset(devices))

    def rows(self, query):
        return self.for_devices(None).rows(query)

    def page(self, query):
        return self.for_devices(None).page(query)


class LogicalSelection:
    """Project shared facts without treating a direct peer as another query root."""

    def __init__(self, snapshot, devices):
        self.snapshot = snapshot
        self.devices = devices
        if devices is None:
            self.outputs = snapshot.outputs
            self.gaps = snapshot.gaps
            self.version = snapshot.version
            return
        self.outputs = tuple(o for o in snapshot.outputs if o.device in devices)
        self.gaps = sum(snapshot.gaps_by_device.get(d, 0) for d in devices)
        self.version = input_version(snapshot.inputs, devices)

    @cached_property
    def links(self):
        if self.devices is None:
            return self.snapshot.links
        return tuple(
            link
            for link in self.snapshot.links
            if link.left[0] in self.devices and link.right[0] in self.devices
        )

    def vlan(self, vlan):
        graph = self.snapshot.vlan(vlan)
        if self.devices is None:
            return graph
        local = graph.subgraph(self.devices).copy()
        local.graph["unresolved"] = [
            gap for gap in graph.graph["unresolved"] if all(d in self.devices for d, _ in gap[0])
        ]
        return local

    @cached_property
    def functions(self):
        graph = self.snapshot.functions
        if self.devices is None:
            return graph
        return graph.subgraph(n for n in graph if n[0] in self.devices)

    def route_gaps(self, *, evidence=False, devices=None):
        paths = self.snapshot.paths
        gaps = list(paths.gaps)
        if evidence:
            # Evaluate the same auxiliary inputs regardless of prior cached queries.
            _ = paths.evidence
            gaps.extend(paths.evidence_gaps)
        selected = self.devices if devices is None else devices
        return [g for g in gaps if selected is None or g["device"] in selected]

    def routes(self, address):
        graph = self.snapshot.paths.routes(address)
        # Only the selected devices' own tables may be expanded. An outbound edge
        # retains the globally resolved peer, interface and ownership locators.
        if self.devices is None:
            return graph
        local = nx.MultiDiGraph()
        for device, data in graph.nodes(data=True):
            if device in self.devices:
                local.add_node(device, **data)
                local.add_edges_from(graph.out_edges(device, data=True, keys=True))
        return local

    def trace(self, source, destination):
        return self.snapshot.paths.trace(source, destination, expand=self.devices)

    def rows(self, query):
        node = query.node
        if query.layer == "l2":
            graph = self.vlan(query.vlan)
        elif query.layer == "l3":
            graph = self.routes(query.address)
        else:
            graph = self.functions
        for source, target, data in graph.edges(data=True):
            devices = (source[0], target[0]) if query.layer == "functional" else (source, target)
            if not node or node in devices:
                yield dict(source=source, target=target, **data)
        if query.layer == "l3":
            for device, data in graph.nodes(data=True):
                if not node or node == device:
                    for stop in data.get("terminals", ()):
                        yield dict(
                            source=device,
                            relation="terminal",
                            observation=data["route_observation"],
                            **stop,
                        )
        if query.layer == "l2":
            for pair, reason, refs in graph.graph["unresolved"]:
                if not node or node in (pair[0][0], pair[1][0]):
                    yield dict(ports=pair, relation="unresolved", reason=reason, refs=refs)

    def page(self, query):
        if hasattr(query, "destination"):
            rows = self.trace(query.source, query.destination)
        else:
            rows = (
                r for r in self.rows(query) if not query.relation or r["relation"] == query.relation
            )
        selected = list(islice(rows, query.limit + 1))
        gaps = []
        if hasattr(query, "destination") or query.layer == "l3":
            node = getattr(query, "node", None)
            gaps = self.route_gaps(
                evidence=hasattr(query, "destination"), devices={node} if node else None
            )
        return dict(
            **({"gaps": gaps} if gaps else {}),
            snapshot=self.version,
            devices=len({o.device for o in self.outputs}),
            captures=len(self.outputs),
            excluded=self.gaps,
            rows=format_logical_refs(selected[: query.limit]),
            truncated=len(selected) > query.limit,
            scope="Static candidates only. Missing data is unknown. Verify cited lines before use.",
        )
