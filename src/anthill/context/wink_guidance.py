"""Specialize an already admitted Wink using only the selected public input."""

import re
from ipaddress import IPv4Address, IPv4Network

from anthill.context.pos_wink import evidence_guidance, guidance, stalled_guidance, task_guidance
from anthill.contracts.base import strict_json
from anthill.host.history import SCOPING, VERIFIER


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


def _repair(batch, view, tools, zh):
    field = None
    for name, args, result in batch:
        if name not in tools or result.get("status") not in ("FAILED", "PARTIAL_SUCCESS"):
            continue
        for error in result.get("errors") or ():
            if not isinstance(error, dict):
                continue
            path = error.get("path")
            if (name == "save_diagnosis" and path == "locations"
                    and args.get("kind") == "CONCLUDE" and not args.get("locations")):
                fields = "device, object, fault_kind, sources"
                return (f"save_diagnosis 缺少有效的顶层 locations。与 summary 同级提交非空数组，"
                        f"每项填入有依据的 {fields}。写进 summary 的标签无效。"
                        if zh else
                        "save_diagnosis needs a nonempty top-level locations array alongside "
                        f"summary. Supply grounded {fields} in each item. Tags inside summary "
                        "do not populate this field.")
            # Keep field hints tied to the offered schema. Never promote arbitrary error
            # messages, rejected values or model-authored summaries into instructions.
            if (not field and isinstance(path, str) and len(path) <= 80
                    and re.fullmatch(r"\w+(?:\[\d+\]|\.\w+)*", path)):
                root = re.split(r"[.\[]", path, maxsplit=1)[0]
                if root in tools[name].get("properties", {}):
                    field = f"{name} → {path}"
            if not error.get("reference"):
                continue
            for e in view.get("evidence_index", ()):
                if (e["evidence_id"] != error.get("reference")
                        or e["observation_id"] != error.get("observation_id")
                        or e["consumption"] != "INDEX_ONLY" or e["referenceable"]
                        or "read_evidence" not in tools):
                    continue
                first, last = e["line_range"]
                ref = f"{e['evidence_id']} ({e['observation_id']} L{first}-{last})"
                return (f"{name} 引用的 {ref} 仅有索引。用 read_evidence 补读并核对原文，"
                        "只修正失败项。删去引用后若依据不足，请收窄断言或保留未知。"
                        if zh else
                        f"{name} referenced index-only {ref}. Use read_evidence to verify the "
                        "span. Repair only failed items. Narrow unsupported claims if removing "
                        "a source.")
    if field:
        return (f"先核对 {field} 的参数要求与上轮错误。保留已成功项，"
                "只修正失败项，缺少依据时先补证。" if zh else
                f"Check {field} against the tool schema and last error. Keep successful items. "
                "Correct only failed items and obtain any missing evidence first.")


def _lines(view):
    for body in view.get("observation_bodies", ()):
        if body.get("stream") != "stdout":
            continue
        first, last = body["line_range"]
        for n, line in enumerate(body["text"].split("\n"), first):
            if n > last:
                break
            yield body["observation_id"], n, line


def _location(view, oid, first, last):
    label = f"{oid} L{first}" + (f"-{last}" if last != first else "")
    for e in view.get("evidence_index", ()):
        if (e["observation_id"] == oid and e["stream"] == "stdout" and e["referenceable"]
                and e["consumption"] == "RESIDENT" and e["line_range"][0] <= first
                and last <= e["line_range"][1]):
            return f"{label} ({e['evidence_id']})"
    return label


def _empty_search(batch, view, zh):
    facts = []
    for name, args, result in batch:
        ids, term = args.get("observation_ids"), args.get("query")
        if (name != "search_observations" or result.get("status") not in {"SUCCEEDED", "UNCHANGED"}
                or result.get("matches") != [] or result.get("truncated") is not False
                or result.get("next_page") is not None or args.get("page", 1) != 1
                or args.get("regex") or not isinstance(term, str)
                or not re.fullmatch(r"[\w.:/-]{2,64}", term)
                or not isinstance(ids, list) or not 1 <= len(ids) <= 4
                or any(not isinstance(i, str) or not re.fullmatch(r"O[1-9]\d*", i) for i in ids)):
            return
        if len(facts) == 2:
            continue
        token = re.compile(r"(?<![\w.-])" + re.escape(term) + r"(?![\w.-])",
                           re.I if args.get("ignore_case") else 0)
        hits = {}
        for oid, n, line in _lines(view):
            if oid not in ids and oid not in hits and token.search(line):
                hits[oid] = _location(view, oid, n, n)
                if len(hits) == 3:
                    break
        scope = ", ".join(ids)
        fact = f"“{term}” 在 {scope} 无匹配" if zh else f"No match for “{term}” in {scope}"
        if hits:
            fact += ("，另见 " if zh else ". Also visible in ") + ", ".join(hits.values())
        facts.append(fact)
    if facts:
        return ("。".join(facts) + "。核对可见命中的上下文或改变查询范围。"
                "空结果仅限所查范围，文本命中仍需验证关联。"
                if zh else ". ".join(facts) +
                ". Try a different investigation strategy. Check visible matches in context "
                "or change scope. An empty search is local. Verify any apparent link.")


def _failed_destination(history, starts):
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
                        and isinstance(args, dict) and args.get("layer") == "l3"
                        and isinstance(args.get("dst_ip"), str)):
                    return IPv4Address(args["dst_ip"])
            except (TypeError, ValueError, RecursionError):
                return
            return


def _route_hint(view, dst, zh):
    """Offer literal cross-references, never infer an active route or a verdict."""
    addresses = {}
    for oid, n, line in _lines(view):
        if match := re.match(r"\s*ip address\s+([\d.]+)(?=\s|$)", line, re.I):
            addresses.setdefault(match[1], (oid, n))
    if not addresses:
        return
    for oid, n, line in _lines(view):
        route = re.search(r"(?<![\w.])([\d.]+/\d{1,2})\s.{0,100}?\bvia\s+([\d.]+)(?=[,\s]|$)", line)
        if not route or route[2] not in addresses:
            continue
        peer, number = addresses[route[2]]
        try:
            network = IPv4Network(route[1])
            if peer == oid or not network.prefixlen or dst not in network:
                continue
            hop = IPv4Address(route[2])
        except ValueError:
            continue
        a = _location(view, oid, n, n)
        b = _location(view, peer, number, number)
        return (f"到 {dst} 的拓扑查询失败。{a} 的 {network} 经 {hop}，{b} 也有该地址。"
                "请核对接口归属、方向与反证。地址相同不足以确认路径，缺少依据时保留未知。"
                if zh else
                f"The topology query to {dst} failed. {a} lists {network} via {hop}. "
                f"{b} lists that address. Check the interface, direction and counterevidence. "
                "This match alone cannot establish a path. Keep unsupported steps open.")


def _reads(batch, view, zh):
    spans = []
    for name, args, result in batch:
        if name == "load_skill" and result.get("status") == "LOADED":
            continue
        oid = args.get("observation_id")
        if (name != "read_observation" or result.get("status") != "UNCHANGED"
                or oid != result.get("observation_id")):
            return
        for first, last in result.get("line_ranges") or ():
            if any(b["observation_id"] == oid and b["stream"] == "stdout"
                   and b["line_range"][0] <= first and last <= b["line_range"][1]
                   for b in view.get("observation_bodies", ())):
                spans.append(_location(view, oid, first, last))
    if spans:
        refs = ", ".join(spans[:3])
        return (f"当前仍可见 {refs}。先核对这些行能支持或反驳哪项判断，"
                "只补查尚缺的范围或其他来源。"
                if zh else f"Review the visible lines in {refs}. Check what they support or "
                "contradict. For an open gap, identify a different source or uncovered range.")


def adaptive_guidance(visible, menu):
    """Do not trigger a Wink, change a receipt or recover text outside the final view."""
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
    zh = bool(re.search(r"[\u3400-\u9fff]", wink["guidance"]))
    tools = {item["function"]["name"]: item["function"].get("parameters", {}) for item in menu}
    if repair := _repair(batch, view, tools, zh):
        return repair
    if wink.get("pattern") in {"stalled_investigation", "repeated_unchanged_evidence"}:
        return
    hint = None
    if (visible.get("capability") == VERIFIER and len(visible.get("inbound", ())) == 1
            and visible.get("report_opportunity", {}).get("reason_code") == "SUSTAINED_NO_PROGRESS"
            and all(name in {"query_topology", "read_observation", "load_skill"}
                    for name, _, _ in batch)):
        if dst := _failed_destination(history, starts):
            hint = _route_hint(view, dst, zh)
    hint = hint or _empty_search(batch, view, zh) or _reads(batch, view, zh)
    if not hint:
        return
    if visible.get("inbound") and "report" in tools:
        hint += ("若受限无法补查，请向委托方报告已核实的事实、反证和未决项。" if zh else
                 " If blocked, report verified facts, counterevidence and gaps to the requester.")
    elif visible.get("capability") == SCOPING and "handoff" in tools:
        hint += ("仅在拓扑范围明确后交接。" if zh else
                 " Hand off only when the topology scope is clear.")
    return hint


def harness_guidance(batch, menu, pattern, *, scoping, verifier):
    """Use only this SDK batch. Earlier tool bodies may have been compacted."""
    tools = {name: tool.get("parameters", {}) for name, tool in menu.items()}
    if repair := _repair(batch, {}, tools, False):
        # DSH carries notices in an ASCII HTTP header.
        if (plain := repair.replace("→", "->")).isascii():
            return plain
    if pattern == "repeated_unchanged_evidence":
        return evidence_guidance(chinese=False)
    if pattern == "stalled_investigation":
        return stalled_guidance(report="report" in menu, low_budget=False, chinese=False)
    if all(name == "bash" for name, _, _ in batch):
        if any(r.get("status") != "COMPLETED" or r.get("truncated")
               or r.get("exit_code") not in (0, 1) for _, _, r in batch):
            return ("Check command errors and truncation. Narrow the read and verify its "
                    "coverage before drawing a conclusion.")
        if all(r.get("output") == "" for _, _, r in batch):
            return ("Bash returned no output. Check exit codes, paths, filters and scope. "
                    "An empty result does not establish absence. Try another authorized source.")
    if all(name == "read_evidence" and r.get("status") == "SUCCEEDED"
           for name, _, r in batch):
        pins = [r["evidence_id"] for _, _, r in batch if re.fullmatch(r"E[0-9]+", r["evidence_id"])]
        refs = ", ".join(pins[:3]) or "the returned evidence"
        return (f"Review {refs} against the exact condition under test. "
                "Identify any missing lines or counterevidence before reading again.")
    if not pattern:
        return None
    if pattern == "Cycle":
        return ("The checks are cycling through prior results. Identify what would distinguish "
                "the remaining explanations and test a different source or condition.")
    if verifier:
        return guidance(pattern, (), report="report" in menu, chinese=False)
    return task_guidance(scoping=scoping, delegated="report" in menu, denied=False, chinese=False)
