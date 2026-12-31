"""Read-only, scope-local candidates. No delivery receipts or evidence grants."""

import re
from collections import Counter, defaultdict
from copy import copy
from ipaddress import IPv4Address
from itertools import islice

import networkx as nx

from anthill.topology.derived import format_logical_refs
from anthill.topology.expansion.inputs import CONFIGS
from anthill.topology.expansion.layer2 import vlan_hints
from anthill.topology.expansion.layer3 import address_rows

_IP = r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)"


def _l2(view, question, hints):
    mentions = defaultdict(list)
    ranges = defaultdict(list)
    for lo, hi, ref in vlan_hints(view.outputs):
        if lo == hi:
            mentions[lo].append(ref)
        else:
            ranges[lo, hi].append(ref)
    explicit = [int(v) for v in re.findall(r"(?i)\bvlan\s*(\d{1,4})\b", question)]
    order = list(
        dict.fromkeys([*hints, *(v for v in explicit if 1 <= v <= 4094), *sorted(mentions)])
    )
    result: dict = dict(
        observed_vlans=sorted(mentions),
        ranges=[dict(first=a, last=b, refs=refs) for (a, b), refs in ranges.items()],
        views=[],
        omitted_vlans=order[8:],
    )
    for vlan in order[:8]:
        graph = view.vlan(vlan)
        # BFS orders the multigraph, including blocked edges. Never infer reachability.
        nodes = []
        roots = []
        seen = set()
        for root in sorted(graph, key=lambda d: (d.upper() not in question.upper(), d)):
            if root in seen:
                continue
            roots.append(root)
            for device in nx.bfs_tree(graph, root, sort_neighbors=sorted):
                seen.add(device)
                neighbors = [
                    dict(peer=peer, **edge)
                    for _, peer, edge in graph.edges(device, data=True)
                    if peer not in seen
                ]
                nodes.append(dict(device=device, neighbors=neighbors))
        gaps = [
            dict(ports=pair, reason=reason, refs=refs)
            for pair, reason, refs in graph.graph["unresolved"]
        ]
        result["views"].append(
            dict(
                vlan=vlan,
                roots=roots,
                nodes=nodes,
                unresolved=gaps,
                mention_refs=mentions[vlan][:1],
            )
        )
    if not view.links:
        result["link_gap"] = "no_resolved_lldp_links"
    return result


def _flow(question, addresses):
    """Bind only an explicit direction and unambiguous local address hints."""
    endpoint = rf"(?:[\w.-]+\s*\(({_IP})\)|({_IP}|[\w.-]+))"
    pairs = re.findall(rf"(?i)(?:\bfrom\s+|从\s*){endpoint}\s*(?:to\s+|到\s*){endpoint}", question)
    if len(pairs) != 1:
        return None
    left_ip, left, right_ip, right = pairs[0]
    resolved = []
    for token in (left_ip or left, right_ip or right):
        try:
            resolved.append(str(IPv4Address(token)))
        except ValueError:
            owners = {row["address"] for row in addresses if row["device"].upper() == token.upper()}
            if len(owners) != 1:
                return None
            resolved.append(owners.pop())
    return tuple(resolved)


def _l3(view, question, hints, flow):
    ips = list(hints)
    for ip in re.findall(_IP, question):
        try:
            ips.append(str(IPv4Address(ip)))
        except ValueError:
            continue
    ips = list(dict.fromkeys(ips))
    addresses = list(address_rows(view.outputs))
    basis = "query_topology" if flow else "symptom"
    flow = flow or _flow(question, addresses)
    tables = {
        o.device: o.observation_id
        for o in view.outputs
        if o.command in {"display ip routing-table", "show ip route", "ip route"}
    }
    result: dict = dict(
        vrf="default",
        route_captures=tables,
        address_hints=ips,
        addresses=addresses[:32],
        omitted_addresses=len(addresses[32:]),
        views=[],
    )
    destinations = list(dict.fromkeys([*([flow[1]] if flow else []), *ips]))
    result["omitted_destinations"] = destinations[4:]
    for ip in destinations[:4]:
        graph = view.routes(ip)
        rows = []
        for device in sorted({o.device for o in view.outputs}):
            data = graph.nodes.get(device, {})
            if "terminals" not in data:
                rows.append(dict(device=device, status="missing_table"))
                continue
            rows.append(
                dict(
                    device=device,
                    observation=data["route_observation"],
                    next_hops=[
                        dict(peer=peer, **edge)
                        for _, peer, edge in graph.out_edges(device, data=True)
                    ],
                    terminals=data["terminals"],
                )
            )
        result["views"].append(dict(destination=ip, forwarding=rows))
    if flow:
        source, destination = flow
        result["candidate_flow"] = dict(source=source, destination=destination, basis=basis)
        for key, a, b in [("paths", source, destination), ("reverse_paths", destination, source)]:
            rows = list(islice(view.trace(a, b), 9))
            result[key] = rows[:8]
            result[key + "_truncated"] = len(rows) > 8
    else:
        result["path_gap"] = "source_and_destination_not_bound"
    return result


def _functional(view):
    groups = defaultdict(lambda: defaultdict(list))
    for source, target, edge in view.functions.edges(data=True):
        device, kind, name = source
        relation = edge["relation"]
        row = dict(edge, source=[kind, name], target=list(target[1:]))
        if target[0] != device:
            row["peer"] = target[0]
        groups[device][relation].append(row)
    result = []
    for device, groups_by_relation in sorted(groups.items()):
        # Show every relation type even when one device has hundreds of interfaces.
        rows = []
        omitted = {}
        for relation, edges in sorted(groups_by_relation.items()):
            limit = 4 if relation == "has_interface" else 12
            rows.extend(edges[:limit])
            if len(edges) > limit:
                omitted[relation] = len(edges) - limit
        result.append(dict(device=device, dependencies=rows, omitted=omitted))
    return result


def project_logical(view, devices, question, *, vlans=(), addresses=(), flow=None):
    view = view.for_devices(devices)
    captured = {o.device for o in view.outputs}
    result: dict = dict(
        devices=len(captured),
        captures=len(view.outputs),
        excluded=view.gaps,
        scope="selected_devices_only",
        missing_devices=sorted(devices - captured),
        missing_configs=sorted(devices - {o.device for o in view.outputs if o.command in CONFIGS}),
        guidance="仅限当前范围的候选关系，缺失为未知。"
        "observation_refs 中每项可直接用于 read_observation 回查原文。"
        "query_topology 可查 l2、l3、functional。l3 同时提供 src_ip 和 dst_ip 推演路径，不模拟 NAT 或策略。",
    )
    for layer, build, args in [
        ("l2", _l2, (question, vlans)),
        ("l3", _l3, (question, addresses, flow)),
        ("functional", _functional, ()),
    ]:
        try:
            result[layer] = build(view, *args)
        except ValueError:
            result[layer] = {"status": "conflicting_or_unparseable_inputs"}
    return format_logical_refs(result)


def compact_logical(view):
    """Under measured pressure keep investigation directions, branch endpoints and gaps."""
    logical = view["logical_topology"].copy()
    if isinstance(logical["functional"], list):
        summary = []
        for item in logical["functional"]:
            counts = Counter(item["omitted"])
            counts.update(row["relation"] for row in item["dependencies"])
            summary.append(dict(device=item["device"], relations=dict(counts)))
        logical["functional"] = summary
    l3 = logical["l3"].copy()
    if "addresses" in l3:
        l3["omitted_addresses"] += len(l3.pop("addresses"))
        for key in ("paths", "reverse_paths"):
            if key in l3:
                l3[key] = [
                    {
                        k: v
                        for k, v in p.items()
                        if k not in {"hops", "observation_refs", "target_observation_refs"}
                    }
                    for p in l3[key]
                ]
        logical["l3"] = l3
    logical["details_omitted"] = True
    revision = copy(view["source_revision"])
    revision["presentation"] = dict(revision["presentation"], compact_logical=True)
    return dict(view, logical_topology=logical, source_revision=revision)
