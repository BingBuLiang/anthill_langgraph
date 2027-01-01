"""Candidate questions from authorized observations, never verdicts or Evidence."""

from collections import defaultdict
from ipaddress import IPv4Address, IPv4Network
from itertools import islice

from anthill.topology.derived import format_logical_refs
from anthill.topology.expansion.inputs import CONFIGS, port
from anthill.topology.expansion.layer3 import address_rows
from anthill.topology.expansion.neighbors import learnings, mac_address
from anthill.topology.expansion.protocols import interface_scopes
from anthill.topology.flow import endpoints, symptom_flow, symptom_vlans


def _membership(ip, values):
    if not values:
        return "未提取显式条件"
    result = "不包含"
    for value in values:
        try:
            if IPv4Address(ip) in IPv4Network(value.replace(" mask ", "/")):
                return "包含"
        except ValueError:
            result = "未解析"
    return result


def _functions(graph, d, ingress, egress, scope, route_refs, emit):
    edges = defaultdict(list)
    for a, b, edge in graph.edges(data=True):
        if a[0] == d:
            edges[edge["relation"]].append((a, b, edge))

    def bindings(kind):
        return {a[2]: (b[2], e["refs"]) for a, b, e in edges[kind]}

    pair = (ingress, egress)
    roles = bindings("nat_role")
    if roles or edges["nat_source"]:
        names = [f"{p} {roles.get(p, ('未知',))[0]}" for p in pair]
        rules = [f"ACL {a[2]} → {b[2]}" for a, b, _ in edges["nat_source"]]
        refs = [r for p in pair if p in roles for r in roles[p][1]]
        refs.extend(r for _, _, e in edges["nat_source"] for r in e["refs"])
        emit(
            d,
            "NAT",
            pair,
            scope,
            " → ".join(names) + "。源转换引用 " + ("、".join(rules) or "未解析"),
            "该方向是否需要转换？核实接口角色、匹配规则、地址池及反向转换。",
            route_refs + refs,
        )
    zones = bindings("in_zone")
    if zones or edges["has_rule"]:
        src, dst = [zones.get(p, (None, ()))[0] for p in pair]
        refs = route_refs + [r for p in pair if p in zones for r in zones[p][1]]
        context = f"{ingress} ({src or '未知'}) → {egress} ({dst or '未知'})"
        candidates = []
        for _, rule, edge in edges["has_rule"]:
            fields = defaultdict(list)
            lines = list(edge["refs"])
            for _, node, data in graph.out_edges(rule, data=True):
                fields[data["relation"]].append(node[2])
                lines.extend(data["refs"])
            if src not in fields["source-zone"] or dst not in fields["destination-zone"]:
                continue
            dest = _membership(scope["dst_ip"], fields["destination-address"])
            if dest == "不包含":
                continue
            source = _membership(scope["src_ip"], fields["source-address"])
            candidates.append(
                f"{rule[2]} {'/'.join(fields['action'])} 显式源范围{source}原始源 IP，"
                f"目的范围{dest}"
            )
            refs.extend(lines)
        emit(
            d,
            "SECURITY_POLICY",
            pair,
            scope,
            context
            + "。"
            + ("；".join(candidates) or "未定位同向候选规则，区域或规则可能未解析。"),
            "核实实际报文、区域、其他规则、服务、顺序和默认动作，是否有效放行？",
            refs,
        )
    if settings := edges["hrp_setting"]:
        names = "、".join(node[2] for _, node, _ in settings)
        emit(
            d,
            "HRP",
            pair,
            scope,
            f"存在 HRP {names} 配置，未推断运行状态。",
            "冗余状态是否影响当前转发归属？",
            route_refs + [r for _, _, e in settings for r in e["refs"]],
        )


def _adjacencies(graph, emit):
    for a, b, edge in graph.edges(data=True):
        if edge["relation"] != "ospf_neighbor":
            continue
        if edge["state"] != "FULL":
            emit(
                a[0],
                "OSPF",
                (a[2], b[2]),
                {},
                f"{a[2]} 邻居 {b[2]} 为 {edge['state']}。",
                "此邻接是否应达到 Full？是否影响当前或备用路径？",
                list(edge["refs"]),
            )


def _vrrp_masters(view, vlans, tables, emit):
    """Compare only enrolled observations for the VLAN under investigation."""
    groups = defaultdict(dict)
    for source, target, edge in view.functions.edges(data=True):
        if edge["relation"] != "vrrp_state" or edge["state"].lower() != "master":
            continue
        for vlan in vlans:
            if source[2].lower() == f"vlanif{vlan}":
                groups[vlan, edge["vrf"], edge["vrid"], target[2]][source[0]] = edge["refs"]
    for (vlan, vrf, vrid, vip), devices in sorted(groups.items()):
        if len(devices) < 2:
            continue
        names = sorted(devices)
        refs = [ref for name in names for ref in devices[name]]
        emit(
            names[0], "VRRP", ("masters", vrf, vrid, vip, tuple(names)), dict(vlan=vlan),
            f"{'、'.join(names)} 的 Vlanif{vlan} VRID {vrid} 均报告 {vip} 为 Master。",
            "核实采集时点、广播域和通告可达性，确认是否存在同时主用。",
            refs,
        )
        if vrf == "default":
            _lookups(view.snapshot.for_devices(names), [vip], tables, emit, refs)


def _access(view, source, scope, emit):
    macs = {}
    for o in view.outputs:
        if o.device == source and o.command == "ip addr":
            for line, ref in o.lines():
                if line.startswith("link/ether "):
                    try:
                        macs[mac_address(line.split()[1])] = ref
                    except ValueError:
                        emit(
                            source,
                            "VLAN",
                            "invalid_mac",
                            scope,
                            "源 MAC 地址解析未完成。",
                            "核对源接口的硬件地址。",
                            [ref],
                        )
                        return
    if len(macs) != 1:
        if macs:
            emit(
                source,
                "VLAN",
                "source_mac",
                scope,
                "发现多个本地 MAC，无法确定接入接口。",
                "核对源接口及其 VLAN。",
                list(macs.values()),
            )
        return
    learned = defaultdict(dict)
    for o in view.outputs:
        try:
            rows = list(learnings(o))
        except ValueError:
            emit(
                o.device,
                "VLAN",
                "learning_parse",
                scope,
                "MAC 表解析未完成。",
                "核对原始 MAC 表完整性。",
                [],
            )
            continue
        for row in rows:
            if row.mac in macs:
                learned[row.vlan][row.device] = row.ref
    if not learned:
        emit(
            source,
            "VLAN",
            "learning",
            scope,
            "当前范围没有定位到源 MAC 的 VLAN 学习记录。",
            "是否需要补查接入路径和转发表？",
            list(macs.values()),
        )
    for vlan, devices in learned.items():
        try:
            _vlan(view, vlan, scope, emit, devices, list(macs.values()))
        except ValueError:
            emit(
                source,
                "VLAN",
                ("parse", vlan),
                scope,
                f"VLAN {vlan} 解析未完成。",
                "核对接入 VLAN 与二层邻接。",
                list(macs.values()),
            )


def _vlan(view, vlan, scope, emit, devices=None, extra=()):
    graph = view.vlan(vlan)
    gaps = list(graph.graph["unresolved"])
    for _, _, e in graph.edges(data=True):
        if e["stp"] != "forwarding":
            gaps.append((e["ports"], "STP " + e["stp"], e["refs"]))
    for pair, reason, refs in gaps:
        if devices is None or all(d in devices for d, _ in pair):
            ports = " ↔ ".join(f"{d} {p}" for d, p in pair)
            emit(
                pair[0][0],
                "STP" if reason.startswith("STP") else "VLAN",
                pair,
                dict(scope, vlan=vlan),
                f"VLAN {vlan} {ports}，{reason}。",
                "核实该链路是否承担业务、两端成员和转发状态。未知不代表阻塞。",
                [*refs, *extra, *(devices[d] for d, _ in pair if devices)],
            )


def _neighbors(h, scope, emit):
    ev = h["evidence"]
    for feature, field in (("ARP", "neighbor"), ("MAC", "fdb"), ("VRRP", "vrrp")):
        state = ev.get(field)
        if state not in {None, "observed", "match"}:
            emit(
                h["device"],
                feature,
                (h["interface"], h["via"]),
                scope,
                f"{h['interface']} 下一跳 {h['via']} 的 {feature} 依据为 {state}。",
                "核实下一跳交付条件，未采集不等于故障。",
                [*h["refs"], *ev["refs"]],
            )


def _lookups(view, targets, tables, emit, basis=()):
    """Retain unresolved alternatives even if a sibling route resolves."""
    for target in dict.fromkeys(targets):
        graph = view.routes(target)
        for device, node in graph.nodes(data=True):
            for branch in node.get("terminals", ()):
                status = branch["status"]
                if status in {"connected", "local"}:
                    continue
                refs = branch.get("refs", ())
                if status == "no_match" and (o := tables.get(node["route_observation"])):
                    refs = [ref for _, ref in o.lines()]
                emit(
                    device,
                    "L3",
                    ("lookup", status, branch.get("interface"), branch.get("via")),
                    dict(dst_ip=target),
                    f"查询 {target} 的路由分支为 {status}，下一跳 {branch.get('via', '未知')}。",
                    "核实该设备、路由域和分支对业务的适用性。",
                    [*refs, *basis],
                )


def questions(view, symptom, flow=None, vlans=(), addresses=()):
    """Use the same bounded branches as the default topology projection."""
    items = {}
    tables = {o.observation_id: o for o in view.outputs}

    def emit(device, feature, key, scope, context, question, refs):
        definition = format_logical_refs(
            dict(scope=scope, context=context, question=question, refs=refs)
        )
        items.setdefault((device, feature, key, tuple(sorted(scope.items()))), definition)

    for d, count in view.snapshot.gaps_by_device.items():
        if count and (view.devices is None or d in view.devices):
            emit(
                d,
                "TOPOLOGY",
                "capture",
                {},
                f"{count} 份回显无法用于拓扑分析。",
                "核对采集完整性及业务影响，必要时补查。",
                [],
            )
    if not view.outputs:
        return items
    configs = {o.device for o in view.outputs if o.command in CONFIGS}
    names = sorted({o.device for o in view.outputs})
    anchor = next((d for d in names if d in symptom.upper()), names[0])
    scope = {}
    try:
        functions = view.functions
        _adjacencies(functions, emit)
    except ValueError:
        functions = None
        emit(
            anchor, "TOPOLOGY", "functions", {}, "功能依赖解析未完成。", "核对配置与协议状态。", []
        )
    try:
        vlans = sorted(set(vlans).union(symptom_vlans(symptom)))
        for vlan in vlans:
            try:
                _vlan(view, vlan, {}, emit)
            except ValueError:
                emit(
                    anchor,
                    "VLAN",
                    ("parse", vlan),
                    {},
                    f"VLAN {vlan} 解析未完成。",
                    "核对 VLAN 与二层邻接观测。",
                    [],
                )
        if functions is not None and vlans:
            _vrrp_masters(view, vlans, tables, emit)
        _lookups(view, addresses, tables, emit)
        resolve_scope = interface_scopes(view.outputs)
        owners = []
        for output in view.outputs:
            try:
                rows = list(address_rows([output], resolve_scope=resolve_scope))
            except ValueError:
                emit(
                    output.device,
                    "L3",
                    "address",
                    {},
                    "接口地址解析未完成。",
                    "核对接口地址与路由域。",
                    [],
                )
                continue
            owners.extend(rows)
        if not flow and not view.snapshot.paths.incomplete:
            flow = symptom_flow(symptom, owners)
        if not flow:
            if pair := endpoints(symptom):
                emit(
                    anchor,
                    "L3",
                    "endpoints",
                    dict(source=pair[0], destination=pair[1]),
                    "症状中的端点尚未绑定到唯一地址，无法推演候选路径。",
                    "核对端点及路由域，用 query_topology 指定源和目的 IP。",
                    [],
                )
            return items
        anchor = next((r["device"] for ip in flow for r in owners if r["address"] == ip), anchor)
        src, dst = flow
        scope = dict(src_ip=src, dst_ip=dst)
        if (
            anchor in view.snapshot.paths.invalid
            and not view.snapshot.paths.owner_devices(dst)
            and view.snapshot.paths.owner_devices(src) == {anchor}
            and not view.snapshot.paths.incomplete
        ):
            emit(
                anchor,
                "L3",
                "route",
                scope,
                "去程起点路由表解析未完成，回程起点地址归属未知。",
                "核对起点路由表与目的地址归属。",
                [],
            )
            return items
        for reverse, (a, b) in enumerate(((src, dst), (dst, src))):
            direction = "原地址回程" if reverse else "去程"
            for index, branch in enumerate(islice(view.trace(a, b), 9)):
                devices = branch["devices"]
                if index == 8:
                    emit(
                        anchor,
                        "L3",
                        (direction, "limit"),
                        scope,
                        direction + "分支超出展示范围。",
                        "是否仍有相关的未展开路径？",
                        [],
                    )
                    break
                if not devices:
                    emit(
                        anchor,
                        "L3",
                        (direction, "source"),
                        scope,
                        f"调查域内{direction} {a} 地址归属未确定，"
                        f"{branch['status']}。挂靠设备不代表归属。",
                        "核实端点身份与地址归属。",
                        branch["refs"],
                    )
                    continue
                anchor = devices[0]
                terminal = branch.get("terminal", {})
                status = branch["status"]
                hops = list(branch["hops"])
                if status != "target":
                    refs = list(terminal.get("refs", []))
                    if status == "no_match" and (o := tables.get(terminal.get("observation"))):
                        refs = [ref for _, ref in o.lines()]
                    if hops:
                        refs.extend(hops[-1]["refs"])
                    device = (
                        devices[-2]
                        if status == "outside_scope" and len(devices) > 1
                        else devices[-1]
                    )
                    via = f" {terminal['via']}" if terminal.get("via") else ""
                    emit(
                        device,
                        "L3",
                        (
                            direction,
                            status,
                            devices[-1],
                            terminal.get("interface"),
                            terminal.get("via"),
                        ),
                        scope,
                        f"{direction}至 {b} 在 {devices[-1]} "
                        + ("路由表解析未完成" if status == "route_table_unusable" else "未完成")
                        + f"，{status}{via}。",
                        "核对地址归属、路径、路由域及地址变换，缺少依据时补查。",
                        refs,
                    )
                if index == 0 and not reverse:
                    _access(view, anchor, scope, emit)
                # A failed next-hop lookup can still establish the local egress.
                if terminal.get("interface") and terminal.get("refs"):
                    hops.append(dict(terminal, device=devices[-1]))
                for h in hops:
                    if h.get("evidence"):
                        _neighbors(h, scope, emit)
                for prev, h in zip(hops, hops[1:], strict=False):
                    if h["device"] not in configs:
                        emit(
                            h["device"],
                            "TOPOLOGY",
                            "config",
                            scope,
                            "候选转发设备缺少可解析配置。",
                            "补查接口、策略或地址转换等功能依赖。",
                            [*prev["refs"], *h["refs"]],
                        )
                    if reverse:
                        continue
                    if functions is None:
                        continue
                    _functions(
                        functions,
                        h["device"],
                        port(prev["peer_interface"]),
                        port(h["interface"]),
                        scope,
                        [*prev["refs"], *h["refs"]],
                        emit,
                    )
    except ValueError:
        emit(
            anchor,
            "TOPOLOGY",
            "parse",
            scope,
            "拓扑输入冲突或解析未完成。",
            "请回查原始观测和未解析的业务条件。",
            [],
        )
    return items
