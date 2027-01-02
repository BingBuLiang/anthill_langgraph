"""Specialize an already admitted Wink using only the selected public input."""

import re
from collections import defaultdict
from ipaddress import IPv4Address

from anthill.context.cognition_projection import cognition_tree
from anthill.contracts.base import strict_json
from anthill.evidence.coverage import range_gaps
from anthill.host.history import VERIFIER
from anthill.topology.expansion.inputs import CONFIGS, CliOutput
from anthill.topology.expansion.layer3 import address_rows
from anthill.topology.expansion.routes import longest_match, parse_routes


def _batch(history, start, feedback):
    """Pair within one assistant turn. Call IDs may be reused across turns."""
    calls = history[start].get("tool_calls", ())
    if len(calls) != len(feedback):
        return []
    pairs = []
    for slot, (call, row) in enumerate(zip(calls, feedback, strict=True)):
        pos = start + 1 + slot
        if pos >= len(history):
            return []
        tool = history[pos]
        fn = call["function"]
        if (row.get("ordinal") != slot or row.get("name") != fn["name"]
                or row.get("native_tool_call_id") != call["id"]
                or tool["role"] != "tool" or tool["tool_call_id"] != call["id"]):
            return []
        try:
            args = strict_json(fn["arguments"])
            result = strict_json(tool["content"])
        except (TypeError, ValueError, RecursionError):
            return []
        if not isinstance(args, dict) or not args or not isinstance(result, dict):
            return []
        pairs.append((fn["name"], args, result))
    return pairs


def _schema_hint(name, schema, args, path, zh):
    """Follow a reported path in the offered schema, including local array item definitions."""
    if (not isinstance(path, str) or len(path) > 80
            or not re.fullmatch(r"\w+(?:\[\d+\]|\.\w+)*", path)):
        return

    def resolve(node):
        ref = node.get("$ref", "")
        if ref.startswith("#/$defs/"):
            return schema.get("$defs", {}).get(ref[8:], {})
        return node

    node = schema
    for key, index in re.findall(r"(?:^|\.)(\w+)|\[(\d+)\]", path):
        node = resolve(node.get("items", {}) if index else node.get("properties", {}).get(key, {}))
        if not node:
            return
    details = [f"{name} → {path}"]
    if path in schema.get("properties", {}) and path not in args:
        peers = ", ".join([k for k in schema["properties"] if k in args][:4])
        details.append("缺少顶层字段" if zh else "missing top-level field")
        if peers:
            details.append(f"与 {peers} 同级" if zh else f"alongside {peers}")
    if kind := node.get("type"):
        details.append(str(kind))
    if node.get("type") == "array":
        if count := node.get("minItems"):
            details.append(f"至少 {count} 项" if zh else f"minItems={count}")
        node = resolve(node.get("items", {}))
        if item := node.get("type"):
            details.append(f"元素类型 {item}" if zh else f"items of type {item}")
    if required := node.get("required"):
        details.append(("必填 " if zh else "required ") + ", ".join(required[:6])
                       + (" …" if len(required) > 6 else ""))
    return " · ".join(details)


def _repair(batch, view, tools, zh):
    for name, args, result in batch:
        status = result.get("status")
        if name not in tools or status not in ("FAILED", "PARTIAL_SUCCESS"):
            continue
        hints = []
        for error in result.get("errors") or ():
            if not isinstance(error, dict):
                continue
            ref = error.get("reference")
            if ref and "read_evidence" in tools:
                for e in view.get("evidence_index", ()):
                    if (e["evidence_id"] == ref
                            and e["observation_id"] == error.get("observation_id")
                            and e["consumption"] == "INDEX_ONLY" and not e["referenceable"]):
                        first, last = e["line_range"]
                        span = f"{ref} ({e['observation_id']} L{first}-{last})"
                        hints.append(f"{name} 引用的 {span} 仅有索引。用 read_evidence 补读核实"
                                     if zh else f"{name} referenced index-only {span}. "
                                     "Use read_evidence to verify the claim")
                        break
            if len(hints) < 2 and (field := _schema_hint(name, tools[name], args,
                                                        error.get("path"), zh)):
                hints.append(field)
            if len(hints) >= 2:
                break
        if hints:
            if status == "PARTIAL_SUCCESS":
                action = ("保留已成功项，只修正失败项。" if zh else
                          "Keep successful items. Correct only failed items.")
            else:
                action = ("对照回执修正参数，核实所需依据后再提交。" if zh else
                          "Check the receipt, arguments and sources before retrying.")
            return " · ".join(hints) + ("。" if zh else ". ") + action


def _location(view, oid, first, last):
    label = f"{oid} L{first}" + (f"-{last}" if last != first else "")
    for e in view.get("evidence_index", ()):
        if (e["observation_id"] == oid and e["stream"] == "stdout" and e["referenceable"]
                and e["consumption"] == "RESIDENT" and e["line_range"][0] <= first
                and last <= e["line_range"][1]):
            return f"{label} ({e['evidence_id']})"
    return label


def _fragments(view):
    """Omit incomplete or redacted spans whose physical line numbers cannot be recovered."""
    for b in view.get("observation_bodies", ()):
        if b.get("stream") != "stdout" or b.get("partial"):
            continue
        first, last = b["line_range"]
        text = b["text"]
        if text.count("\n") + int(not text.endswith("\n")) == last - first + 1:
            yield b


def _search(args, result, view, bodies, zh):
    ids, term = args.get("observation_ids"), args.get("query")
    if (result.get("matches") != [] or result.get("truncated") is not False
            or result.get("next_page") is not None or args.get("page", 1) != 1
            or args.get("regex") or not isinstance(term, str)
            or not re.fullmatch(r"[\w.:/-][\w.:/ -]{0,62}[\w.:/-]", term)
            or not isinstance(ids, list) or not 1 <= len(ids) <= 4
            or any(not isinstance(i, str) or not re.fullmatch(r"O[1-9]\d*", i) for i in ids)):
        return
    token = re.compile(r"(?<![\w.-])" + re.escape(term) + r"(?![\w.-])",
                       re.I if args.get("ignore_case") else 0)
    hits = {}
    for b in bodies:
        oid = b["observation_id"]
        if oid in ids or oid in hits:
            continue
        if match := token.search(b["text"]):
            n = b["line_range"][0] + b["text"].count("\n", 0, match.start())
            hits[oid] = _location(view, oid, n, n)
            if len(hits) == 3:
                break
    scope = ", ".join(ids)
    fact = f"“{term}” 在 {scope} 无匹配" if zh else f"No match for “{term}” in {scope}"
    if hits:
        fact += ("，核对其他可见命中 " if zh else ". Check other visible matches in ")
        fact += ", ".join(hits.values())
    return fact


def _material_hints(batch, view, bodies, zh):
    hints, spans = [], []
    for name, args, result in batch:
        if result.get("status") != "UNCHANGED":
            continue
        if name == "search_observations" and len(hints) < 2:
            if hint := _search(args, result, view, bodies, zh):
                hints.append(hint)
        if name != "read_observation" or len(spans) >= 3:
            continue
        oid = args.get("observation_id")
        if not oid or oid != result.get("observation_id"):
            continue
        # Line ranges are inclusive. range_gaps uses half-open intervals.
        coverage = [(b["line_range"][0], b["line_range"][1] + 1, oid)
                    for b in bodies if b["observation_id"] == oid]
        for first, last in result.get("line_ranges") or ():
            if not range_gaps((first, last + 1), coverage):
                spans.append(_location(view, oid, first, last))
                if len(spans) == 3:
                    break
    if hints:
        hints = [("。".join(hints) + "。空结果仅限所查范围，需核实关联。" if zh else
                  ". ".join(hints) + ". An empty result is local. Verify any apparent link.")]
    if spans:
        refs = ", ".join(spans)
        hints.append(f"当前仍可见 {refs}。核对这些行能支持或反驳哪项判断。"
                     if zh else f"Review {refs}. Check what these lines support or contradict.")
    return " ".join(hints)


def _failed_query(history, starts):
    """Use only the most recent visible topology query, including its paired response."""
    for start in reversed(starts[-4:]):
        for slot, call in reversed(list(enumerate(history[start].get("tool_calls", ())))):
            fn = call["function"]
            if fn["name"] != "query_topology":
                continue
            pos = start + 1 + slot
            if (pos >= len(history) or history[pos]["role"] != "tool"
                    or history[pos].get("tool_call_id") != call["id"]):
                return
            try:
                args = strict_json(fn["arguments"])
                result = strict_json(history[pos]["content"])
                if (isinstance(result, dict) and result.get("status") == "FAILED"
                        and not result.get("errors") and isinstance(args, dict)
                        and args.get("layer") == "l3" and args.get("vrf", "default") == "default"
                        and isinstance(args.get("dst_ip"), str)):
                    return IPv4Address(args["dst_ip"]), args.get("device")
            except (TypeError, ValueError, RecursionError):
                return
            return


def _route_hint(view, bodies, dst, scope, zh):
    """Cross-check default-domain candidates using the project's topology readers."""
    captures = {row["observation_id"]: (device, row)
                for device, rows in view.get("observation_summary", {}).items() for row in rows
                if row.get("status", "SUCCEEDED") == "SUCCEEDED" and not row.get("truncated")
                and not row.get("error") and row.get("total_lines")}
    owners = defaultdict(set)
    tables = {}
    for b in bodies:
        oid = b["observation_id"]
        if oid not in captures:
            continue
        device, row = captures[oid]
        command = row["command"]
        first, last = b["line_range"]
        text = b["text"]
        try:
            if command in CONFIGS:
                # Ignore a trailing open block. Its VRF binding may be out of view.
                lines = text.splitlines()
                end = max((i for i, line in enumerate(lines, 1) if line.strip() in {"!", "#"}),
                          default=0)
                output = CliOutput(device, command, "\n".join(lines[:end]), oid)
                for address in address_rows([output]):
                    n = first + address["refs"][-1][1] - 1
                    owners[address["address"]].add((device, oid, n))
            elif first == 1 and last == row["total_lines"] and scope in (None, device):
                routes = parse_routes(CliOutput(device, command, text, oid), "default")
                if routes:
                    if device in tables:
                        return
                    tables[device] = longest_match(routes, dst)
        except ValueError:
            return
    candidates = []
    for device, matches in tables.items():
        if len(matches) != 1:
            continue
        route = matches[0]
        hop = str(route.via)
        if not route.via or len(owners[hop]) != 1:
            continue
        peer, config, number = next(iter(owners[hop]))
        if peer == device or route.interface.lower().startswith(("null", "blackhole")):
            continue
        oid, line = route.refs[0]
        a = _location(view, oid, line, route.refs[-1][1])
        b = _location(view, config, number, number)
        candidates.append(f"{a} ({route.prefix}) → {hop} ↔ {b}")
    if len(candidates) == 1:
        return (f"到 {dst} 的查询失败。核对默认路由域中的候选关联 {candidates[0]}。"
                "请检查接口归属、方向与反证，不能仅凭地址相同确认路径。" if zh else
                f"Query to {dst} failed. Check the default-domain candidate {candidates[0]}. "
                "Check interface ownership, direction and counterevidence before inferring a path.")


def _focus(visible, zh):
    """Use direct public links on the exact assigned version. No inferred graph edges."""
    graph = visible["projection"].get("cognition", {})
    focus = graph.get("focus")
    if not focus or visible.get("capability") != VERIFIER or len(visible.get("inbound", ())) != 1:
        return
    tree = cognition_tree(visible) if "nodes" in graph else graph
    node = next((x for x in tree.get("hypotheses", ()) if x["ref"] == focus), None)
    if not node:
        return
    labels = []
    for field, label in (("refuted_by", "反证" if zh else "counterevidence"),
                         ("supported_by", "支持" if zh else "support"),
                         ("sources", "依据" if zh else "sources")):
        pins = [x["ref"] for x in node.get(field, ()) if re.fullmatch(r"E\d+|C\d+@\d+", x["ref"])]
        if pins:
            labels.append(f"{label} {', '.join(pins[:2])}")
    if focus in tree.get("unavailable_dependencies_of", ()):
        labels.append("部分依据不可见" if zh else "some dependencies are unavailable")
    if labels:
        return (f"复核 {focus} 的已登记关系（{'，'.join(labels)}）。" if zh else
                f"Review recorded links for {focus} ({', '.join(labels)}).")


def adaptive_guidance(visible, menu):
    """Specialize an admitted Wink only. Leave triggers, permissions and receipts untouched."""
    wink = visible.get("pos_wink")
    if (not wink or not menu or visible.get("events") or visible.get("handoff")
            or visible.get("backlog")
            or visible.get("time_budget", {}).get("phase") == "FINALIZING"):
        return
    view = visible["projection"]
    history = view.get("native_history", ())
    starts = [i for i, m in enumerate(history) if m["role"] == "assistant"]
    if not starts or not (batch := _batch(history, starts[-1], view.get("feedback", ()))):
        return
    base = wink["guidance"]
    zh = bool(re.search(r"[\u3400-\u9fff]", base))
    tools = {item["function"]["name"]: item["function"].get("parameters", {}) for item in menu}
    if repair := _repair(batch, view, tools, zh):
        return repair

    pattern = wink.get("pattern")
    hints = []
    if pattern == "Cycle" and len(starts) >= 2:
        order = []
        for i in starts[-4:]:
            names = [c["function"]["name"] for c in history[i].get("tool_calls", ())]
            if names and all(n in tools for n in names):
                order.append("+".join(names[:2]) + ("…" if len(names) > 2 else ""))
        if len(order) >= 2:
            hints.append(("近期操作 " if zh else "Recent actions ") + " → ".join(order)
                         + ("。" if zh else "."))
    if (pattern in {"Static", "Drift", "stalled_investigation", "repeated_unchanged_evidence"}
            or visible.get("report_opportunity")):
        if focus := _focus(visible, zh):
            hints.append(focus)

    query = None
    if (visible.get("report_opportunity", {}).get("reason_code") == "SUSTAINED_NO_PROGRESS"
            and visible.get("capability") == VERIFIER and len(visible.get("inbound", ())) == 1
            and all(name in {"query_topology", "read_observation", "load_skill"}
                    for name, _, _ in batch)):
        query = _failed_query(history, starts)
    if query or any(name in {"read_observation", "search_observations"}
                    and result.get("status") == "UNCHANGED" for name, _, result in batch):
        bodies = list(_fragments(view))
        route = query and _route_hint(view, bodies, *query, zh)
        if detail := route or _material_hints(batch, view, bodies, zh):
            hints.append(detail)
    if hints:
        return " ".join([base, *hints])
