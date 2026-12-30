"""Read-only logical views. Derived rows never acquire physical entity IDs or citation pins."""

from functools import cached_property
from itertools import islice

from anthill.topology.expansion import (
    PathExplorer,
    functional_graph,
    lldp_links,
    route_graph,
    vlan_graph,
)
from anthill.topology.expansion.layer2 import Link
from anthill.topology.versions import topology_version


def input_version(rows):
    return topology_version([(o.device, o.command, o.observation_id) for o in rows])


class LogicalTopology:
    def __init__(self, outputs, gaps):
        self.outputs = tuple(outputs)
        self.gaps = gaps
        self.version = input_version(self.outputs)

    @cached_property
    def paths(self):
        return PathExplorer(self.outputs)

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
        return vlan_graph([o for o in self.outputs if "lldp" not in o.command], vlan, self.links)

    def rows(self, query):
        node = query.node
        if query.layer == "l2":
            graph = self.vlan(query.vlan)
        elif query.layer == "l3":
            graph = route_graph(self.outputs, query.address)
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
            rows = self.paths.trace(query.source, query.destination)
        else:
            rows = (
                r for r in self.rows(query) if not query.relation or r["relation"] == query.relation
            )
        selected = list(islice(rows, query.limit + 1))
        return dict(
            snapshot=self.version,
            devices=len({o.device for o in self.outputs}),
            captures=len(self.outputs),
            excluded=self.gaps,
            rows=selected[: query.limit],
            truncated=len(selected) > query.limit,
            scope="Static candidates only. Missing data is unknown. Verify cited lines before use.",
        )
