"""Tabular reading aid for selected relationships in functional.json."""

from collections import defaultdict

from anthill.host.shared_files import table_line


def _refs(row):
    parts = []
    for ref in row["observation_refs"]:
        ranges = ref["line_range"]
        if isinstance(ranges[0], int):
            ranges = [ranges]
        lines = ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)
        parts.append(f"{ref['observation_id']}:{lines}")
    return " / ".join(parts)


def functional_markdown(data):
    lines = [
        "# 功能拓扑",
        "",
        "> **解析范围有限**　当前解析规则尚未覆盖所有设备命令、配置语法和回显格式。"
        "即使原文中有相关配置或协议状态，表格和 `functional.json` 也可能遗漏。"
        "未列出或标为“—”不能证明该功能、状态或依赖关系不存在。下结论前请核对原始配置和运行回显。",
        "",
    ]
    if data.get("status"):
        lines.append("当前快照无法解析或读取，请核对原始观测。")
        data = {"snapshot": "—", "captures": 0, "excluded": 0, "rows": [], **data}
    lines += [
        f"快照 `{data['snapshot']}`，纳入 {data['captures']} 份回显，排除 {data['excluded']} 份。",
        "",
        "表格仅展示部分关系，全部已解析关系见 `functional.json`。"
        "通过 `observation_index.json` 按观测 ID 查找原文件，冒号后为原文行号。",
    ]
    labels = {
        "hrp_track": "跟踪接口",
        "hrp_setting": "配置项",
        "hrp_remote": "心跳对端",
        "hrp_peer_candidate": "候选对端",
        "defines_pool": "地址池",
        "defines_acl": "定义 ACL",
        "nat_role": "接口角色",
        "nat_source": "源地址转换",
    }
    vrrp = defaultdict(lambda: defaultdict(list))
    ospf, hrp, nat, zones = [], [], [], []
    for row in data["rows"]:
        device, kind, source = row["source"]
        if kind == "device":
            source = "设备配置"
        peer, _, target = row["target"]
        relation = row["relation"]
        if relation in {"vrrp", "vrrp_state"}:
            key = row["vrf"], row["vrid"], target, source, device
            vrrp[key][relation].append(row)
        elif relation == "ospf_neighbor":
            ospf.append(
                (device, source, row["vrf"], row["router_id"], target, row["state"], _refs(row))
            )
        elif relation.startswith("hrp_"):
            dest = target if device == peer else f"{peer} / {target}"
            hrp.append((device, source, labels.get(relation, relation), dest, _refs(row)))
        elif relation in {"nat_role", "nat_source", "defines_pool", "defines_acl"}:
            if relation == "defines_pool":
                target = f"{target} ({row['first']}–{row['last']})"
            if row.get("overload"):
                target += " (overload)"
            nat.append((device, source, labels[relation], target, _refs(row)))
        elif relation == "in_zone":
            zones.append((device, source, target, _refs(row)))

    def table(title, headings, rows):
        if rows:
            names = headings.split()
            lines.extend(
                ["", f"## {title}", "", table_line(names), table_line(["---"] * len(names))]
            )
            lines.extend(table_line(row) for row in rows)

    groups = []
    for (vrf, vrid, vip, interface, device), group in sorted(vrrp.items()):
        config = " / ".join(_refs(r) for r in group["vrrp"]) or "—"
        for state in group["vrrp_state"] or [None]:
            groups.append(
                (
                    device,
                    interface,
                    vrf,
                    vrid,
                    vip,
                    config,
                    state["state"] if state else "—",
                    _refs(state) if state else "—",
                )
            )
    table("VRRP 配置与观测", "设备 接口 VRF VRID 虚拟IP 配置行 状态 状态行", groups)
    table("OSPF 邻居", "设备 接口 VRF Router-ID 邻居IP 状态 原文", ospf)
    table("HRP 配置与候选对端", "设备 来源 关系 目标 原文", hrp)
    table("NAT 与 ACL", "设备 来源 关系 目标 原文", nat)
    table("安全区域", "设备 接口 区域标识 原文", zones)
    if data.get("agent_relations") or data.get("challenges"):
        lines.extend(["", "以下为调查线索，未经独立验证。反证对应的关系 ID 见 functional.json。"])

    def author(row):
        suffix = "（快照已变化，请复查）" if row["snapshot_changed"] else ""
        return f"{row['origin']} / {row['actor']}{suffix}"

    table(
        "Agent 补充",
        "ID 来源 起点 关系 终点 依据 证据 说明",
        [
            (
                r["id"],
                author(r),
                r["source"],
                r["relation"],
                r["target"],
                r["basis"],
                ", ".join(r["evidence_refs"]),
                r.get("note", "—"),
            )
            for r in data.get("agent_relations", [])
        ],
    )
    table(
        "反证",
        "ID 来源 针对关系 证据 说明",
        [
            (r["id"], author(r), r["challenges"], ", ".join(r["evidence_refs"]), r["note"])
            for r in data.get("challenges", [])
        ],
    )
    return "\n".join(lines) + "\n"
