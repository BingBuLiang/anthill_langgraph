"""Read-only, scope-local candidates. No delivery receipts or evidence grants."""

import re
from collections import defaultdict
from copy import copy
from ipaddress import IPv4Address
from itertools import islice
from typing import Any

from anthill.topology.derived import format_logical_refs
from anthill.topology.expansion import functional_graph
from anthill.topology.expansion.inputs import CONFIGS
from anthill.topology.expansion.layer2 import vlan_hints
from anthill.topology.expansion.layer3 import address_rows

_IP = r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)"


def _l2(view, question, hints, ports):
    mentions = defaultdict(list)
    ranges = defaultdict(list)
    for lo, hi, ref in vlan_hints(view.outputs):
        if lo == hi:
            mentions[lo].append(ref)
        else:
            ranges[lo, hi].append(ref)
    path_vlans = [
        int(m[1])
        for _, name in ports
        if (m := re.fullmatch(r"Vlan(?:if)?(\d{1,4})", name, re.I)) and 1 <= int(m[1]) <= 4094
    ]
    explicit = [int(v) for v in re.findall(r"(?i)\bvlan\s*(\d{1,4})\b", question)]
    order = list(
        dict.fromkeys(
            [*path_vlans, *hints, *(v for v in explicit if 1 <= v <= 4094), *sorted(mentions)]
        )
    )
    links = defaultdict(list)
    unresolved = defaultdict(list)
    mentioned_only = []
    for vlan in order[:8]:
        try:
            graph = view.vlan(vlan)
        except ValueError:
            unresolved[(), "unparseable", ()].append(vlan)
            continue
        for _, _, edge in graph.edges(data=True):
            key = edge["ports"], edge["tagged"], edge["stp"]
            links[key].append(dict(vlan=vlan, refs=edge["refs"]))
        for issue in graph.graph["unresolved"]:
            unresolved[issue].append(vlan)
        if not graph.number_of_edges():
            if vlan in mentions:
                mentioned_only.append(vlan)
            elif not graph.graph["unresolved"]:
                unresolved[(), "no_observed_adjacency", ()].append(vlan)
    notes = []
    if not view.links:
        notes.append("当前范围未解析出 LLDP 邻接，不能据此断定没有物理连接。")
    if mentioned_only:
        notes.append("mentioned_only 仅表示回显提及该 VLAN，未解析出邻接，不能确认其生效或连通。")
    if order[8:]:
        notes.append(
            "omitted_vlans 超出 8 个视图的上限，可用 query_topology 指定 layer=l2 和 vlan 补查。"
        )
    reasons = {
        "membership": "无法确认两端接口均属于该 VLAN。",
        "tag_mismatch": "两端的 VLAN 标签方式不一致。",
        "unparseable": "输入冲突或解析失败，未生成该 VLAN 视图。",
        "no_observed_adjacency": "未从现有输入解析出该 VLAN 的邻接关系。",
    }
    return dict(
        description="展示 VLAN 和二层邻接。mentions 为提及位置，ranges 为原文中的编号范围。",
        note="".join(notes) or None,
        adjacencies=[
            dict(ports=pair, tagged=tagged, stp=stp, vlans=vlans)
            for (pair, tagged, stp), vlans in links.items()
        ],
        mentioned_only=mentioned_only,
        unresolved=[
            dict(ports=pair, reason=reason, note=reasons[reason], vlans=vlans, refs=refs)
            for (pair, reason, refs), vlans in unresolved.items()
        ],
        omitted_vlans=order[8:],
        mentions={str(v): _locations(refs) for v, refs in sorted(mentions.items())},
        ranges=[dict(first=a, last=b, refs=refs) for (a, b), refs in ranges.items()],
        link_gap=None if view.links else "no_resolved_lldp_links",
    )


def _capture_gap(output, reason):
    return dict(
        status="UNRESOLVED",
        reason=reason,
        note="此份回显的接口地址解析未完成。"
        if reason == "address_parse_failed"
        else "此份回显的网络功能解析未完成。",
        observation_refs=[
            dict(
                observation_id=output.observation_id, line_range=[1, len(output.text.splitlines())]
            )
        ],
    )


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


def _l3(view, question, hints, flow, interfaces, gaps):
    ips = list(hints)
    for ip in re.findall(_IP, question):
        try:
            ips.append(str(IPv4Address(ip)))
        except ValueError:
            continue
    ips = list(dict.fromkeys(ips))
    candidates = []
    for output in sorted(view.outputs, key=lambda o: (o.device, o.command, o.observation_id)):
        try:
            for row in address_rows([output]):
                candidates.append(row)
                # A Master VIP is an ownership candidate, not an interface IP.
                if output.command != "display vrrp verbose":
                    fields = interfaces[row["interface"], output.device, "default"]
                    fields["ipv4"][row["address"]].update(row["refs"])
        except ValueError:
            gaps.append(_capture_gap(output, "address_parse_failed"))
    basis = "query_topology" if flow else "symptom"
    if not flow and not gaps:
        flow = _flow(question, candidates)
    result: dict = dict(description="按路由和接口信息推演候选三层转发路径。")
    if flow:
        source, destination = flow
        summary: dict = dict(source=source, destination=destination, vrf="default", basis=basis)
        for field, ip in (("source_device", source), ("destination_device", destination)):
            owners = {r["device"] for r in candidates if r["address"] == ip}
            if len(owners) == 1 and not gaps:
                summary[field] = owners.pop()
        summary["limitations"] = "回程按原始源地址查表，未模拟 NAT，未验证安全策略及实际可达性。"
        result["candidate_flow"] = summary
        for key, a, b in [("forward", source, destination), ("reverse", destination, source)]:
            try:
                paths = list(islice(view.trace(a, b), 9))
            except ValueError:
                summary[key] = "conflicting_or_unparseable_inputs"
                result.setdefault("unresolved_directions", []).append(key)
                continue
            result[key + "_paths"] = paths[:8]
            if len(paths) > 8:
                result[key + "_paths_truncated"] = True
            summary[key] = [
                dict(status=p["status"], at=p["devices"][-1] if p["devices"] else None)
                for p in paths[:8]
            ]
    else:
        result["path_gap"] = "source_and_destination_not_bound"
        result["reason"] = "当前未能同时确定业务源地址和目的地址，无法推演端到端路径。"

    destinations = list(dict.fromkeys([*([flow[1]] if flow else []), *ips]))
    result["omitted_destinations"] = destinations[4:]
    for ip in destinations[:4]:
        try:
            graph = view.routes(ip)
        except ValueError:
            result["status"] = "conflicting_or_unparseable_inputs"
            result.setdefault("unresolved_destinations", []).append(ip)
            continue
        # Only remove identical displayed branches, including their evidence.
        paths = []
        if flow:
            if ip == flow[1]:
                paths.extend(result.get("forward_paths", []))
            if ip == flow[0]:
                paths.extend(result.get("reverse_paths", []))
        for device in sorted({o.device for o in view.outputs}):
            data = graph.nodes.get(device, {})
            row = dict(destination=ip, device=device)
            if "terminals" not in data:
                if any(
                    p["devices"] and p["devices"][-1] == device and p["status"] == "missing_table"
                    for p in paths
                ):
                    continue
                row["status"] = "missing_table"
            else:
                hops = [h for p in paths for h in p["hops"] if h["device"] == device]
                stops = [
                    p["terminal"] for p in paths if "terminal" in p and p["devices"][-1] == device
                ]
                row["next_hops"] = [
                    dict(peer=peer, **edge)
                    for _, peer, edge in graph.out_edges(device, data=True)
                    if not any(h["peer"] == peer and edge.items() <= h.items() for h in hops)
                ]
                row["terminals"] = [
                    s for s in data["terminals"] if not any(s.items() <= t.items() for t in stops)
                ]
                if not row["next_hops"] and not row["terminals"]:
                    continue
                row["observation"] = data["route_observation"]
            result.setdefault("other_forwarding", []).append(row)
    notes = []
    if result.get("other_forwarding"):
        notes.append("other_forwarding 补充已展示路径之外的查表结果。")
    if result["omitted_destinations"]:
        notes.append(
            "omitted_destinations 超出 4 个地址的上限，可用 query_topology 指定 dst_ip 补查。"
        )
    if result.get("forward_paths_truncated") or result.get("reverse_paths_truncated"):
        notes.append("标记 truncated 的方向仅列前 8 条分支，可用 query_topology 提高 limit 补查。")
    if result.get("unresolved_directions") or result.get("unresolved_destinations"):
        notes.append("输入冲突或无法解析，列出的方向或目的地址未完成推演。")
    if notes:
        result["note"] = "".join(notes)
    return result


_L3_NOTES = {
    "outside_scope": "候选路径离开默认展示范围，后续跳未展开，可在授权范围内继续查询。",
    "unknown_source": "当前范围内无法定位源地址所属设备。",
    "ambiguous_source": "源地址归属不唯一，无法确定起点。",
    "missing_table": "当前无可用路由表，无法继续查表。",
    "no_match": "本次查表未匹配目的地址，不能据此判定业务不可达。",
    "unknown_owner": "无法确定下一跳地址对应的设备和接口。",
    "ambiguous_owner": "下一跳地址对应多个候选设备或接口。",
    "unresolved_gateway": "无法继续解析网关的递归下一跳。",
    "recursive_loop": "递归解析下一跳时重复遇到同一条路由。",
    "loop": "候选路径重复经过同一设备。",
    "target": "候选路径到达目标地址所属设备，未验证实际收包。",
    "local": "查表地址归属当前设备。",
    "self_next_hop": "下一跳地址归属当前设备。",
    "connected": "匹配直连路由，尚未确认对端。",
    "discard": "匹配指向丢弃接口的路由。",
    "candidate": "存在可继续推演的下一跳。",
    "not_collected": "没有可用于此项核对的表或回显。",
    "not_seen": "已有相关回显，未见匹配记录。",
    "other_interface": "仅在其他接口观察到对应邻居。",
    "unresolved": "邻居记录未能提供可用的 MAC 地址。",
    "conflict": "相关观测或归属关系不一致，需回查原文。",
    "unverified": "未完成 VRRP 下一跳与虚拟 MAC 核对，不能据此判断主备状态。",
    "match": "邻居 MAC 与对应 VRRP 虚拟 MAC 一致。",
    "ambiguous": "同一 MAC 对应多个学习端口。",
    "observed": "已找到匹配的观测记录。",
    "conflicting_or_unparseable_inputs": "输入冲突或解析失败，相关路由或路径推演未完成。",
}


def _l3_context(l3, view):
    """Read structured references before path rendering turns them into table cells."""
    cited = set()
    statuses = set()

    def visit(row):
        if isinstance(row, list):
            for part in row:
                visit(part)
        elif isinstance(row, dict):
            for key, value in row.items():
                if key in {"refs", "target_refs"}:
                    cited.update(oid for oid, _ in value)
                elif key in {"status", "neighbor", "fdb", "vrrp"}:
                    statuses.add(value)
                elif key == "statuses":
                    statuses.update(value)
                else:
                    visit(value)

    visit(l3)
    l3["status_notes"] = {k: text for k, text in _L3_NOTES.items() if k in statuses}
    ids = {o.observation_id for o in view.outputs}
    # Scoped route edges can already cite a peer outside the selected devices.
    return [
        dict(id=o.observation_id, device=o.device, command=o.command)
        for o in view.snapshot.outputs
        if o.observation_id in ids or o.observation_id in cited
    ]


def _table(headers, rows):
    def line(cells):
        return "|" + "|".join(str(c).replace("|", r"\|").replace("\n", " ") for c in cells) + "|"

    return "\n".join([line(headers), line(["---"] * len(headers)), *(line(r) for r in rows)])


def _render_paths(l3, interfaces):
    ports = defaultdict(list)
    for direction, label in (("forward", "去程"), ("reverse", "回程")):
        for index, path in enumerate(l3.get(direction + "_paths", []), 1):
            tag = f"{label}{index}"
            back_to = l3["candidate_flow"]["source" if direction == "forward" else "destination"]
            path["branch"] = tag
            if direction == "reverse":
                path.update(
                    lookup_destination=l3["candidate_flow"]["source"],
                    nat_simulated=False,
                    limitation="使用原始源地址查表，不能据此判定实际回程不可达。",
                )
            rows = []
            evidence = []
            ingress = "—"
            for hop in path.pop("hops"):
                device, peer = hop["device"], hop["peer"]
                out, incoming = hop["interface"], hop["peer_interface"]
                ports[device, out].append(tag + "出")
                ports[peer, incoming].append(tag + "入")
                rows.append(
                    [
                        device,
                        ingress,
                        out,
                        hop["via"],
                        peer,
                        incoming,
                        hop["protocol"],
                        hop["prefix"],
                        _locations(hop["refs"]),
                    ]
                )
                ingress = incoming
                observed = hop["evidence"].copy()
                check = observed.pop("vrrp", None)
                if check:
                    states = interfaces.get((incoming, peer, "default"), {}).get("vrrp_state", {})
                    observed["vrrp"] = dict(
                        vip=hop["via"],
                        owner_mac_check=check,
                        observed_states=[
                            dict(vrid=vrid, state=state, refs=sorted(refs))
                            for (vrid, vip, state), refs in states.items()
                            if vip == hop["via"]
                        ],
                    )
                evidence.append(
                    dict(
                        device=device,
                        next_hop=observed,
                        source_neighbor=hop.get("source_neighbor"),
                        reverse_lookup=dict(destination=back_to, **hop["reverse"]),
                    )
                )
            if rows:
                path["forwarding"] = _table(
                    [
                        "设备",
                        "入接口",
                        "出接口",
                        "下一跳",
                        "对端",
                        "对端接口",
                        "协议",
                        "前缀",
                        "来源",
                    ],
                    rows,
                )
                path["hop_evidence"] = evidence
            if path.pop("return_gaps", None):
                path["return_lookup_limit"] = "逐跳反查未模拟 NAT，不能据此判定实际可达性。"
            terminal = path.get("terminal", {})
            if terminal.get("interface"):
                ports[path["devices"][-1], terminal["interface"]].append(tag + "出")
    return ports


def _function_edges(view, gaps):
    try:
        graph = view.functions
    except ValueError:
        # Never reconstruct cross-device associations from a subset of the snapshot.
        for output in sorted(view.outputs, key=lambda o: (o.device, o.command, o.observation_id)):
            try:
                graph = functional_graph([output])
            except ValueError:
                gaps.append(_capture_gap(output, "functional_parse_failed"))
                continue
            for source, target, edge in graph.edges(data=True):
                yield source, target, edge, output.observation_id
    else:
        for source, target, edge in graph.edges(data=True):
            yield source, target, edge, None


def _locations(refs):
    return ", ".join(f"{oid} L{line}" for oid, line in sorted(set(refs)))


def _interface_table(interfaces, ports):
    columns = dict(
        ipv4="IPv4",
        vrrp="VRRP 配置",
        vrrp_state="VRRP 状态",
        ospf_neighbor="OSPF 邻居",
        in_zone="Zone",
    )
    visible = [k for k in columns if any(fields.get(k) for fields in interfaces.values())]
    missing = [v for k, v in columns.items() if k not in visible]
    rank = {pair: i for i, pair in enumerate(ports)}

    def order(key):
        name, device, vrf = key
        if not ports:
            return key
        return (
            rank.get((device, name), len(rank)) if vrf == "default" else len(rank),
            device,
            name,
            vrf,
        )

    rows = []
    for name, device, vrf in sorted(interfaces, key=order):
        cells = [name, device, vrf]
        for field in visible:
            values = interfaces[name, device, vrf].get(field, {})
            entries = []
            for v, refs in values.items():
                if field == "vrrp_state":
                    v = "VRID {} {} {}".format(*v)
                entries.append(f"{v} ({_locations(refs)})")
            cells.append("; ".join(entries) or "—")
        rows.append(cells)
    table = _table(["接口", "设备", "VRF", *(columns[k] for k in visible)], rows)
    return table + ("\n无可展示数据：" + "、".join(missing) if missing else "")


def _policy_table(rules):
    columns = {
        "source-zone": "From",
        "destination-zone": "To",
        "source-address": "Source",
        "destination-address": "Destination",
        "service": "Service",
        "action": "Action",
    }
    rows = []
    for rule in rules:
        cells = [rule["name"]]
        for field in columns:
            cells.append(
                "; ".join(f"{entry['value']} ({entry['at']})" for entry in rule.get(field, []))
                or "—"
            )
        rows.append([*cells, _locations(rule["refs"])])
    return _table(["Rule", *columns.values(), "规则来源"], rows)


def _nat_tables(nat, acls, local):
    result = {}
    if roles := nat.get("nat_role"):
        result["interfaces"] = _table(
            ["Interface", "NAT Role", "候选路径", "来源"],
            [
                [
                    r["interface"],
                    r["role"],
                    ", ".join(local.get(r["interface"], [])) or "—",
                    _locations(r["refs"]),
                ]
                for r in roles
            ],
        )
    pools = nat.get("defines_pool", [])
    used = set()
    rows = []
    for rule in nat.get("nat_source", []):
        acl, pool = rule["acl"], rule["pool"]
        matches = [p for p in pools if p["pool"] == pool]
        # A name alone cannot choose between conflicting definitions.
        address = "UNRESOLVED"
        if len(matches) == 1:
            p = matches[0]
            address = f"{p['first']}–{p['last']} ({_locations(p['refs'])})"
            used.add(pool)
        if not any(a["name"] == acl for a in acls):
            acl += " (UNRESOLVED)"
        rows.append(
            [acl, pool, address, "Yes" if rule["overload"] else "No", _locations(rule["refs"])]
        )
    if rows:
        result["nat_source"] = _table(["ACL", "Pool", "Address Range", "Overload", "来源"], rows)
    result["defines_pool"] = [p for p in pools if p["pool"] not in used]
    return result


def _render_functions(items, interfaces, ports):
    result = []
    for item in items:
        deps = item["dependencies"]
        device = item["device"]
        if not deps and "gap" not in item:
            continue
        if "security_policies" in deps:
            deps["security_policies"] = _policy_table(deps["security_policies"])
        local = {}
        if item.get("vrf", "default") == "default" and "gap" not in item:
            local = {name: uses for (owner, name), uses in ports.items() if owner == device}
        for name, uses in local.items():
            zones = interfaces.get((name, device, "default"), {}).get("in_zone", {})
            if zones:
                item.setdefault("path_zones", []).append(
                    dict(
                        interface=name,
                        path_use=uses,
                        zones=[dict(name=z, refs=sorted(refs)) for z, refs in zones.items()],
                    )
                )
        if "nat" in deps:
            deps["nat"] = _nat_tables(deps["nat"], deps.get("acl", []), local)
        item["dependencies"] = item.pop("dependencies")
        result.append(item)
    order = list(dict.fromkeys(device for device, _ in ports))
    result.sort(
        key=lambda item: order.index(item["device"]) if item["device"] in order else len(order)
    )
    section: dict = dict(description="展示已解析的网络功能及配置依赖。")
    if result:
        section["devices"] = result
    else:
        section["status"] = "no_additional_parsed_functions"
        section["note"] = "未解析出额外功能依赖，不能据此断定设备未配置相关功能。"
        if interfaces:
            section["note"] += "已提取的接口及协议信息见接口对照表。"
    return section


def _functional(view, interfaces, gaps):
    devices = {}
    rules = {}
    facts = {}
    scopes = {o.observation_id: o.vrf for o in view.outputs}
    for source, target, edge, capture in _function_edges(view, gaps):
        kind = source[1]
        relation, refs = edge["relation"], edge["refs"]
        if relation == "has_interface":
            continue
        vrf = edge.get("vrf", scopes[refs[0][0]])
        # Rule names can repeat in separate policy blocks. Keep their headers distinct.
        header = tuple(refs[:2]) if relation == "has_rule" or kind == "rule" else ()
        attrs = tuple(sorted((k, v) for k, v in edge.items() if k != "refs"))
        facts.setdefault((source, target, attrs, vrf, capture, header), set()).update(refs)

    for (source, target, attrs, vrf, capture, header), lines in facts.items():
        device, kind, name = source
        edge = dict(attrs)
        relation, refs = edge["relation"], sorted(lines)
        item = devices.setdefault(
            (device, vrf, capture or ""), dict(device=device, dependencies={})
        )
        if vrf != "default":
            item["vrf"] = vrf
        deps = item["dependencies"]
        value = target[2]
        if relation in {"vrrp", "vrrp_state", "ospf_neighbor", "in_zone"}:
            if relation.startswith("vrrp"):
                value = (
                    (edge["vrid"], value, edge["state"])
                    if relation == "vrrp_state"
                    else f"VRID {edge['vrid']} {value}"
                )
            elif relation == "ospf_neighbor":
                value = f"{value} RID {edge['router_id']} {edge['state']}"
            interfaces[name, device, vrf][relation][value].update(refs)
        elif relation == "has_rule" or kind == "rule":
            # Both the declaration and the conditions cite the same two header lines.
            key = device, vrf, header
            if key not in rules:
                rule = dict(name=value if relation == "has_rule" else name, refs=header)
                rules[key] = rule
                deps.setdefault("security_policies", []).append(rule)
            if relation != "has_rule":
                rules[key].setdefault(relation, []).append(
                    dict(value=value, at=_locations(lines.difference(header)))
                )
        elif relation in {"nat_role", "defines_pool", "nat_source"}:
            nat = deps.setdefault("nat", {})
            if relation == "nat_role":
                row = dict(interface=name, role=value)
            elif relation == "defines_pool":
                row = dict(pool=value, first=edge["first"], last=edge["last"])
            else:
                row = dict(acl=name, pool=value, overload=edge["overload"])
            nat.setdefault(relation, []).append(dict(row, refs=refs))
        elif relation.startswith("hrp_"):
            row: dict = dict(value=value, refs=refs)
            if kind == "interface":
                row["interface"] = name
            if target[0] != device:
                row.update(peer=target[0], vrf=vrf)
            deps.setdefault("hrp", {}).setdefault(relation[4:], []).append(row)
        elif relation in {"has_zone", "defines_acl"}:
            deps.setdefault(target[1], []).append(dict(name=value, refs=refs))
        else:
            deps.setdefault("unresolved", []).append(
                dict(edge, source=source, target=target, refs=refs)
            )
        if capture:
            item["gap"] = "snapshot_associations_unresolved"
            item["reason"] = "无法联合解析当前快照，仅保留单份回显的事实，跨观测关联未确认。"
    return [devices[d] for d in sorted(devices)]


def _nonempty(value: Any) -> Any:
    """Omit unavailable fields, never false flags or zero values."""
    if isinstance(value, dict):
        return {
            k: _nonempty(v)
            for k, v in value.items()
            if v is not None and v != [] and v != {} and v != ()
        }
    if isinstance(value, list):
        return [_nonempty(v) for v in value]
    return value


def project_logical(view, devices, question, *, vlans=(), addresses=(), flow=None) -> dict:
    view = view.for_devices(devices)
    captured = {o.device for o in view.outputs}
    interfaces = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    gaps = []
    l3 = _l3(view, question, addresses, flow, interfaces, gaps)
    index = _l3_context(l3, view)
    items = _functional(view, interfaces, gaps)
    ports = _render_paths(l3, interfaces)
    try:
        l2 = _l2(view, question, vlans, ports)
    except ValueError:
        l2 = dict(
            description="展示 VLAN 和二层邻接。",
            status="conflicting_or_unparseable_inputs",
            reason="输入冲突或解析失败，二层视图未完成。",
        )
    result = dict(
        scope="selected_devices_only",
        devices=len(captured),
        captures=len(view.outputs),
        guidance=dict(
            scope="仅展开选定设备，未展示不代表不存在。"
            + (
                "索引还列出路径已引用的范围外观测，不计入 captures。"
                if len(index) > len(view.outputs)
                else ""
            ),
            legend="O 为观测 ID，L 为原始回显行号。括号内为来源，— 表示暂无可展示数据。",
        ),
        candidate_flow=l3.pop("candidate_flow", None),
        l3=l3,
        l2=l2,
        functional=_render_functions(items, interfaces, ports),
        interface_comparison_note=(
            "按接口名称并列对照，路径相关接口优先。IPv4 为接口地址，VRRP 配置列出 VRID 和虚拟 IP，"
            "VRRP 状态来自运行观测。OSPF 邻居依次为邻居地址、Router ID 和邻接状态。"
            if interfaces
            else None
        ),
        interface_comparison=_interface_table(interfaces, ports) if interfaces else None,
        observation_index=index,
        gaps=gaps,
        excluded=view.gaps,
        excluded_note="部分采集记录不可用，未纳入本次投影。" if view.gaps else None,
        missing_devices=sorted(devices - captured),
        missing_configs=sorted(devices - {o.device for o in view.outputs if o.command in CONFIGS}),
    )
    return _nonempty(format_logical_refs(result))


def compact_logical(view):
    """Under measured pressure keep branch endpoints, lookup limits and gaps."""
    logical = view["logical_topology"].copy()
    functional = logical["functional"].copy()
    if "devices" in functional:
        functional["devices"] = [
            dict(
                {k: v for k, v in item.items() if k not in {"dependencies", "path_zones"}},
                details="OMITTED",
            )
            for item in functional["devices"]
        ]
    elif "interface_comparison" in logical:
        functional["note"] = "未解析出额外功能依赖，接口及协议明细已省略。"
    logical["functional"] = functional
    if "interface_comparison" in logical:
        logical.pop("interface_comparison_note", None)
        logical["interface_comparison"] = "OMITTED"
    l3 = logical["l3"].copy()
    for key in ("forward_paths", "reverse_paths"):
        if key in l3:
            l3[key] = [
                {
                    k: v
                    for k, v in p.items()
                    if k
                    not in {
                        "forwarding",
                        "hop_evidence",
                        "observation_refs",
                        "target_observation_refs",
                    }
                }
                for p in l3[key]
            ]
    logical["l3"] = l3
    logical["details_omitted"] = True
    logical["omission_reason"] = (
        "受上下文预算限制，部分明细已省略，可用 query_topology 或 read_observation 补查。"
    )
    revision = copy(view["source_revision"])
    revision["presentation"] = dict(revision["presentation"], compact_logical=True)
    return dict(view, logical_topology=logical, source_revision=revision)
