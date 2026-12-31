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

    def routes(self, ip):
        """Shared read-only candidate graph for one IPv4 destination."""
        if ip not in self._graphs:
            self._graphs[ip] = route_graph(self._outputs, ip, self._vrf)
        return self._graphs[ip]

    def trace(self, source: str, destination: str, *, expand=None) -> Iterator[dict]:
        """Yield every branch including loops and unresolved terminals. Swap IPs for return paths.

        'target' describes address ownership only. Reverse lookup checks the original
        source prefix at each hop, not end-to-end reachability or a translated flow.
        expand bounds traversal only. Owners and routes use the full snapshot.
        An absent or out-of-scope source is undisclosed to scoped callers.
        """
        source, destination = str(IPv4Address(source)), str(IPv4Address(destination))
        starts = self._owners.get(source, {})
        if expand is not None and not any(d in expand for d, _ in starts):
            yield dict(devices=[], hops=[], status="unknown_source", candidates=[], refs=[])
            return
        if len(starts) != 1:
            visible = {k: v for k, v in starts.items() if expand is None or k[0] in expand}
            yield dict(
                devices=[],
                hops=[],
                status="ambiguous_source" if starts else "unknown_source",
                candidates=sorted(visible),
                refs=sorted(set().union(*visible.values())),
            )
            return
        start = next(iter(starts))[0]
        targets = self._owners.get(destination, {})
        end = next(iter(targets))[0] if len(targets) == 1 else None
        forward, reverse = self.routes(destination), self.routes(source)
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
            if expand is not None and node not in expand:
                yield dict(branch, status="outside_scope")
                continue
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
                if not hops and (expand is None or peer in expand):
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
