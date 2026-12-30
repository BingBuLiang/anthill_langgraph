"""Branch-preserving IPv4 route queries over one immutable selection of CLI observations."""

from collections.abc import Iterable, Iterator
from ipaddress import IPv4Address

from .evidence import ForwardingEvidence
from .inputs import CliOutput, snapshot
from .layer3 import _addresses, route_graph


class PathExplorer:
    """Reuse destination projections within one snapshot and VRF. No NAT is inferred."""

    def __init__(self, outputs: Iterable[CliOutput], vrf: str = "default"):
        self._outputs = tuple(snapshot(outputs))
        self._vrf = vrf
        self.evidence = ForwardingEvidence(self._outputs)
        self._owners = {}
        self._graphs = {}
        for output in self._outputs:
            for ip, interface, refs in _addresses(output, vrf):
                owners = self._owners.setdefault(str(ip), {})
                owners.setdefault((output.device, interface), set()).update(refs)

    def _graph(self, ip):
        if ip not in self._graphs:
            self._graphs[ip] = route_graph(self._outputs, ip, self._vrf)
        return self._graphs[ip]

    def trace(self, source: str, destination: str) -> Iterator[dict]:
        """Yield every branch including loops and unresolved terminals. Swap IPs for return paths.

        'target' describes address ownership only. Reverse lookup checks the original
        source prefix at each hop, not end-to-end reachability or a translated flow.
        """
        source, destination = str(IPv4Address(source)), str(IPv4Address(destination))
        starts = self._owners.get(source, {})
        if len(starts) != 1:
            yield dict(
                devices=[],
                hops=[],
                status="ambiguous_source" if starts else "unknown_source",
                candidates=sorted(starts),
                refs=sorted(set().union(*starts.values())),
            )
            return
        start = next(iter(starts))[0]
        targets = self._owners.get(destination, {})
        end = next(iter(targets))[0] if len(targets) == 1 else None
        forward, reverse = self._graph(destination), self._graph(source)
        stack = [([start], [])]
        while stack:
            devices, hops = stack.pop()
            node = devices[-1]
            branch = dict(
                devices=devices,
                hops=hops,
                refs=sorted(next(iter(starts.values()))),
                neighbor_gaps=[
                    h["device"] for h in hops if h["evidence"]["neighbor"] != "observed"
                ],
                return_gaps=[h["device"] for h in hops if "no_match" in h["reverse"]["statuses"]],
            )
            if node == end:
                yield dict(
                    branch, status="target", target_refs=sorted(next(iter(targets.values())))
                )
                continue
            if node in devices[:-1]:
                yield dict(branch, status="loop")
                continue
            if node not in forward or "terminals" not in forward.nodes[node]:
                yield dict(branch, status="missing_table")
                continue
            for stop in forward.nodes[node]["terminals"]:
                terminal = dict(stop, observation=forward.nodes[node]["route_observation"])
                if stop["status"] in {"connected", "unknown_owner", "ambiguous_owner"}:
                    terminal["evidence"] = self.evidence.lookup(
                        node, self._vrf, stop["via"], stop["interface"]
                    )
                yield dict(branch, status=stop["status"], terminal=terminal)
            for _, peer, edge in forward.out_edges(node, data=True):
                evidence = self.evidence.check(node, peer, edge, self._vrf)
                hop = dict(
                    edge,
                    device=node,
                    peer=peer,
                    evidence=evidence,
                    reverse=self._return_lookup(reverse, node),
                )
                if not hops:
                    hop["source_neighbor"] = self.evidence.lookup(
                        peer, self._vrf, source, edge["peer_interface"]
                    )
                stack.append((devices + [peer], hops + [hop]))

    @staticmethod
    def _return_lookup(graph, node):
        """Keep parallel return routes, including any unresolved sibling."""
        if node not in graph or "terminals" not in graph.nodes[node]:
            return {"statuses": ["missing_table"], "refs": []}
        rows = graph.nodes[node]["terminals"]
        statuses = {r["status"] for r in rows}
        refs = {ref for r in rows for ref in r.get("refs", ())}
        for _, _, edge in graph.out_edges(node, data=True):
            statuses.add("candidate")
            refs.update(edge["refs"])
        return dict(
            statuses=sorted(statuses),
            refs=sorted(refs),
            observation=graph.nodes[node]["route_observation"],
        )
