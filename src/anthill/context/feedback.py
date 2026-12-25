"""History-derived feedback for the next decision, without scheduling changes."""

from json import dumps
from re import fullmatch

from pydantic import ValidationError

from anthill.contracts.base import strict_json
from anthill.tools.feedback import action_result
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS
from anthill.evidence.tools import (
    InspectEvidenceAction,
    ReadObservation,
    RecordEvidence,
    SearchObservations,
)
from anthill.host.history import COGNITION_WRITE_EVENTS, GENERAL
from anthill.host.tools import ACTIONS
from anthill.network.tools import new_observation
from anthill.topology.tools import TOPOLOGY_WRITE_EVENTS

STALL_ROUNDS = 3
REPEATED_DENIAL = "REPEATED_ACTION_DENIED"

# Legacy tool names still interpreted in this module. Each group is removed as
# the named tools migrate; the read group depends on read result semantics
# (material delivery, exact ranges, restore and citation eligibility) and moves
# together with the read tools in M6.
LEGACY_DEPENDENCIES = {
    "material_read_facts": (
        "M6: read_observation, read_cli, search_observations, recall_context, "
        "inspect_evidence"
    ),
    "evidence_and_diagnosis_writes": "M6: record_evidence; M5: save_diagnosis",
    "cognition_effects": "M4: cognition writes",
    "protocol_action_recovery": "M7: request; M5: finish_diagnosis",
}


def protocol_rejection(event):
    if event.get("outcome") == "REJECTED":
        return next((issue for issue in event.get("detail") or ()
                     if issue.get("error_type") == "tool_protocol_leakage"), None)
    return None


def diagnostic_read_guidance(visible):
    """Describe this authorized view only. The Host owns admission and recovery."""
    notice = visible.get("stall_feedback") or {}
    if (notice.get("reason_code") != "REPEATED_READ" or not notice.get("guidance")
            or visible["events"] or visible.get("backlog") or visible.get("handoff")
            or visible.get("report_opportunity")):
        return None

    view = visible["projection"]
    candidates = view.get("diagnostic_hypotheses")
    outbound = visible.get("outbound")
    receipts = view.get("feedback")
    if not all(isinstance(rows, list) for rows in (candidates, outbound, receipts)):
        return None
    remaining = notice.get("remaining_corrections")
    if "remaining_corrections" in notice and (type(remaining) is not int or remaining < 1):
        return None
    # The latest native receipt index carries the rejection code without the outcome.
    denied = [row for row in receipts if row.get("reason_code") == "REPEATED_READ_NO_NEW_MATERIAL"]
    if denied:
        if remaining is None or any(row.get("name") != "read_observation"
                                    or row.get("outcome", "REJECTED") != "REJECTED"
                                    for row in denied):
            return None
        phase = "上轮至少一项重复读取被拒绝，该项未交付新材料。"
        if remaining == 1:
            return (phase + "若本轮再次命中阻断且没有进展，可能进入等待或系统失败。"
                    "请重新评估哪些行动能改变判断。仅在确实无法补齐关键条件时，"
                    "可按当前任务的结果要求评估部分诊断或主动弃权。")
    else:
        phase = "重复读取没有带来新材料。"
        if remaining is not None:
            phase += "再次读取相同且仍完整可见的范围可能被拒绝。"

    if outbound:
        return phase + "请核对在途请求的范围，避免重复请求，也可调查其他未决问题。"
    if any(report.get("applicable") is True
           for item in candidates for report in item.get("reports", ())):
        return phase + "请对照当前适用报告、反证和未决条件，重新评估已有解释。"
    if candidates:
        return phase + "请复核已有假设和反证。必要时可修订假设，或就明确的检验问题考虑独立验证。"

    if denied:
        return (phase + "请重新检查当前解释和反证。若有可检验的因果机制，可登记假设，"
                "收到版本引用后再考虑独立验证。也可针对能区分候选解释的缺口继续调查。")
    if "evidence_index" in view:
        resident = {row["version_ref"] for row in view["evidence_index"]
                    if row.get("consumption") == "RESIDENT"}
        phase += f"当前可见 {len(resident)} 条证据正文。"
    return (phase + "当前未见已登记假设。请核对已有材料是否回答了调查问题，并考虑反证。"
            "若已有可检验的因果解释，可先登记假设。若仍有缺口，可针对影响判断的条件继续调查。")


def _recent_read_facts(view):
    """Describe indexed receipts in the last authorized native batch only."""
    history = view.get("native_history", ())
    # A provider can reuse call IDs across assistant turns.
    start = next((i for i in reversed(range(len(history)))
                  if history[i]["role"] == "assistant"), None)
    if start is None:
        return []
    calls = history[start].get("tool_calls", ())
    tools = {m["tool_call_id"]: m for m in history[start + 1:] if m["role"] == "tool"}
    facts = []
    for row in view.get("feedback", ()):
        if row["name"] != "read_observation":
            continue
        slot = row.get("ordinal")
        key = row.get("native_tool_call_id")
        if type(slot) is not int or not 0 <= slot < len(calls) or key not in tools:
            continue
        call = calls[slot]
        if call["id"] != key or call["function"]["name"] != row["name"]:
            continue
        try:
            request = ReadObservation.model_validate(strict_json(call["function"]["arguments"]))
            receipt = strict_json(tools[key]["content"])
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(receipt, dict) or receipt.get("name") != row["name"]:
            continue
        result = receipt.get("result")
        if (receipt.get("outcome") == "REJECTED"
                and receipt.get("reason_code") == "REPEATED_READ_NO_NEW_MATERIAL"):
            state = "重复读取被拒，未返回新材料"
        elif (receipt.get("outcome") == "EXECUTED" and isinstance(result, dict)
              and result.get("observation_id") == request.observation
              and result.get("status") == "OK" and result.get("text")
              and result.get("reused") is True and not result.get("window_truncated")
              and (not request.lines or list(request.lines) == result.get("lines_read"))
              and (not request.byte_range or list(request.byte_range) == result.get("byte_range"))):
            # A cache hit alone does not establish prior delivery to this actor.
            state = "已返回缓存原文"
        else:
            continue
        if request.lines:
            span = f"第{request.lines[0]}～{request.lines[1]}行"
        elif request.byte_range:
            span = f"字节[{request.byte_range[0]}, {request.byte_range[1]})"
        else:
            span = "首个窗口"
        facts.append(f"{request.observation} {span}（{state}）")
        if len(facts) == 3:
            break
    return facts


def recovery_guidance(visible, menu):
    """Suggest only available actions, using the same receipts the model can see."""
    notice = visible.get("stall_feedback") or {}
    if (notice.get("reason_code") not in {"REPEATED_READ", "REPEATED_NO_PROGRESS"}
            or visible["events"] or visible.get("backlog") or visible.get("handoff")
            or visible.get("report_opportunity")):
        return None
    view = visible["projection"]
    receipts = view.get("feedback", ())
    names = {r["name"] for r in receipts}
    ids = {r["native_tool_call_id"] for r in receipts
           if r["name"] in {"record_evidence", "save_diagnosis"} and "native_tool_call_id" in r}
    writes = [strict_json(m["content"]) for m in view.get("native_history", ())
              if m.get("tool_call_id") in ids]
    writes.extend(r for r in receipts if r["name"] in {"record_evidence", "save_diagnosis"}
                  and "result" in r)
    evidence, saved = [], []
    for row in writes:
        result = row.get("result")
        name = row.get("name")
        if (name == "record_evidence" and isinstance(result, dict)
                and result.get("status") == "UNCHANGED"):
            evidence.extend(result.get("evidence_refs", ()))
        if name == "save_diagnosis" and row.get("status") == "UNCHANGED" and result:
            saved.append(result)
    lines = [notice["guidance"]]
    reads = []
    if (visible.get("capability") == GENERAL and visible.get("owner")
            and visible["owner"] == visible.get("instance_handle") and "read_observation" in names):
        reads = _recent_read_facts(view)
        if reads:
            lines.append("上轮读取请求：" + "、".join(reads) + "。")
    if notice["reason_code"] == "REPEATED_NO_PROGRESS":
        if "query_topology" in names:
            lines.append("相同的拓扑查询未提供新信息。")
        if not reads and names & {"read_cli", "read_observation"}:
            lines.append("重复读取未提供新材料，请核对已有内容或调查未覆盖的范围。")
    if evidence:
        lines.append(f"证据 {'、'.join(dict.fromkeys(evidence))} 已存在，请直接复用。")
    if saved:
        lines.append(f"结果 {'、'.join(dict.fromkeys(saved))} 已保存，请核对覆盖情况。")
    if notice.get("remaining_corrections") == 1 and notice["reason_code"] == "REPEATED_NO_PROGRESS":
        lines.append("仅剩一次纠正机会。继续重复可能进入等待或因停滞而终止。")

    available = {item["function"]["name"] for item in menu}
    suggestions = []

    def suggest(tool, condition):
        if tool in available and tool not in names:
            suggestions.append(f"- {tool}  {condition}")

    if visible.get("outbound"):
        suggest("wait", "仅在只能靠在途回复推进时等待。")
    elif saved:
        suggest("finish_diagnosis", "若满足结案条件，单独一轮提交仍有效的结果。")
    if visible.get("inbound"):
        suggest("report", "若已能评估委托问题，报告证据、反证与未决条件。")
    candidates = view.get("diagnostic_hypotheses", ())
    if candidates:
        if not visible.get("outbound") and any(
            not any(r.get("applicable") for r in item.get("reports", ())) for item in candidates
        ):
            suggest("request", "若已有版本仍待独立验证且尚未委托，发起验证。")
        suggest("update_hypothesis", "若现有假设的机制、对象或依据有变化，修订该假设。")
    elif not saved:
        suggest("update_hypothesis", "若已有可检验的因果解释，登记假设。")
    if "query_topology" in names:
        suggest("read_cli", "若仍缺设备事实，选择能区分候选解释的新命令。")
    if names & {"read_cli", "read_observation"}:
        suggest("record_evidence", "仅保存尚未登记且能支持判断的片段。")
    if view.get("observation_summary"):
        suggest("search_observations", "若仍缺事实，定位尚未核实的配置或状态。")
    return "\n".join(lines + suggestions[:3])


def _visible_read(action, resident, confirmed):
    result = action_result(action) or {}
    if (action["outcome"] != "EXECUTED" or not isinstance(result, dict)
            or not result.get("text") or not result.get("_archive_digest")
            or not result.get("observation_id") or not result.get("stream")
            or result.get("window_truncated") or result.get("error_code")):
        return False
    start, end = result.get("start_byte"), result.get("end_byte")
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        return False
    if action["name"] in OBSERVATION_READ_ACTIONS:
        if (result.get("status") != "OK" or not result.get("_redelivered")
                or result.get("byte_range") != [start, end]):
            return False
        # A line selection can end at EOF before the requested last line.
        if result.get("requested_lines") and result.get("_selection_end_byte") != end:
            return False
    elif action["name"] == "read_cli":
        if (result.get("status") != "SUCCEEDED" or result.get("cli_status") != "OUTPUT_PRESENT"
                or not result.get("_redelivered") or result.get("physical_reads") != 0
                or result.get("raw_delivery") != "ATTACHED"):
            return False
    elif action["name"] == "inspect_evidence":
        if result.get("status") != "CURRENT" or result.get("byte_range") != [start, end]:
            return False
    else:
        return False
    return window_visible(result, resident, confirmed)


def window_visible(result, resident, confirmed):
    # Intersect the input manifest with its own delivery receipt, not all prior deliveries.
    spans = [(a, b, pin) for oid, stream, a, b, pin in resident
             if oid == result.get("observation_id") and stream == result.get("stream")
             and pin in confirmed]
    return not range_gaps((result["start_byte"], result["end_byte"]), spans)


def diagnostic_read_feedback(history, journal, actor, task_id, basis):
    """Use the confirmed input of each completed turn, never its subsequent tool results."""
    threshold = 3
    if len(history) < threshold or not basis.get("execution"):
        return None
    # A fourth qualifying turn means the same interval was already reported.
    rounds = 0
    receipt = None
    for event in reversed(journal):
        kind = event["kind"]
        if (event.get("task_id") == task_id and event.get("changed", True)
                and kind in {"cognition_committed", "relation_retracted", "result_proposed"}):
            break
        if event.get("actor") != actor:
            continue
        if kind in {"delivery", "closed", "read_attribution", "read_context_changed"}:
            break
        if kind == "material_delivered":
            if event.get("feature_transition"):
                break
            receipt = event
            continue
        if kind != "invoked":
            continue
        previous = event.get("basis") or {}
        if not receipt or receipt.get("turn") != event["turn"] or event.get("selected"):
            break
        if any(previous.get(k) != basis.get(k)
               for k in ("execution", "dependencies", "topology", "case")):
            break
        reply, actions = history[-1 - rounds]
        resident = previous.get("presentation", {}).get("resident", ())
        confirmed = set(receipt.get("raw_spans", ()))
        if (not actions or len(actions) != len(reply.get("tool_calls", ()))
                or not all(a["turn"] == event["turn"] and _visible_read(a, resident, confirmed)
                           for a in actions)):
            break
        rounds += 1
        if rounds > threshold or rounds == len(history):
            break
        receipt = None
    if rounds == threshold:
        return {
            "kind": "MATERIAL_ALREADY_VISIBLE",
            "guidance": "The material read during the last three consecutive turns was already "
                        "fully visible in your context. These reads did not provide new source "
                        "material.\n\nConsider what the existing observations support or rule out. "
                        "If further investigation is necessary, prioritize unread material or "
                        "observations that can distinguish between possible fault explanations.",
        }
    return None


def topology_discovery_feedback(journal, actor):
    """Advisory projection from recorded actions, never a condition on execution."""
    threshold = 3
    observed = at_last_invocation = 0
    for event in journal:
        kind = event["kind"]
        if kind == "invoked" and event["actor"] == actor:
            at_last_invocation = observed
        if kind != "action" or event["outcome"] != "EXECUTED":
            continue
        result = action_result(event)
        if not isinstance(result, dict):
            continue
        if event["name"] in TOPOLOGY_WRITE_EVENTS:
            if (event.get("runtime_facts") or {}).get("topology_changed") is True:
                observed = at_last_invocation = 0
        elif (event["actor"] == actor and event["name"] == "read_cli"
              and new_observation(result)):
            observed += 1
    if observed // threshold <= at_last_invocation // threshold:
        return None
    return {
        "kind": "TOPOLOGY_UPDATE_SUGGESTED",
        "new_observations_since_topology_update": observed,
        "guidance": "Check whether the new observations establish or revise any task-relevant "
                    "structure. Use record_topology or correct_topology for grounded changes; otherwise "
                    "continue investigating or hand off when ready. Do not invent relationships.",
    }


def action_identity(call):
    fn = call["function"]
    name = fn["name"]
    try:
        args = strict_json(fn["arguments"])
    except (TypeError, ValueError, RecursionError):
        return (name, fn["arguments"]), {}
    if isinstance(args, dict):
        if name in {"read_cli"}:
            if args.pop("refresh_reason", None):
                args["refresh_reason"] = True
            if args.get("hypothesis_refs") == []:
                args.pop("hypothesis_refs")
        if name in OBSERVATION_READ_ACTIONS | OBSERVATION_SEARCH_ACTIONS:
            try:
                model = ReadObservation if name in OBSERVATION_READ_ACTIONS else SearchObservations
                internal = model.model_validate(args)
                args = internal.model_dump(mode="json", exclude_none=True)
            except ValidationError:
                pass  # Preserve the rejected payload's identity without treating it as executable.
        elif name in {"recall_context", "query_topology"}:
            args = {k: v for k, v in args.items() if v is not None}
        if name in OBSERVATION_READ_ACTIONS | OBSERVATION_SEARCH_ACTIONS | {
            "read_cli", "search_evidence", "recall_context", "query_topology",
        }:
            args.pop("purpose", None)
        if name == "finish_diagnosis":
            args.pop("note", None)  # FINISH selects immutable Results.
        if name in ACTIONS:
            for field in ("references", "targets"):
                if isinstance(args.get(field), list):
                    args[field] = sorted(args[field], key=str)
    return (name, dumps(args, sort_keys=True)), args


def rejection_signature(event):
    # SQLite restores JSON arrays as lists, including validation tuples.
    payload = dumps((event.get("detail"), action_result(event)), sort_keys=True)
    return event["outcome"], event.get("reason_code"), event.get("guidance"), payload


def repeated_actions(history, *, journal, actor, task_id, execution, read_rounds=False,
                     occurrences=None, cognition_ids=None, rejection_rounds=False):
    """Yield equivalent calls, their latest event and count. Never expose private events on wire.

    Feedback counts occurrences of the last batch's actions. For Host admission count
    distinct rounds across interleaved reads or consecutive identical denials.
    """
    if not history:
        return

    # Changes are local to referenced objects. Never put private records or arguments on the wire.
    aliases = {short: ref for ref, short in (cognition_ids or {}).items()}
    positions, changed, dependencies = {}, {}, {}
    delivered, attachments = set(), {}
    boundary, same_execution = 0, True
    for pos, row in enumerate(journal, 1):
        kind = row["kind"]
        if kind == "invoked" and row["actor"] == actor:
            same_execution = (row.get("basis") or {}).get("execution") == execution
            if not same_execution:
                boundary = pos
        elif kind == "action" and row["actor"] == actor:
            if not same_execution:
                boundary = pos + 1
            positions[row["turn"], row["ordinal"]] = pos
            result = action_result(row)
            if (isinstance(result, dict) and "text" in result and result.get("material_ref")
                    and not result.get("_redelivered")):
                attachments[result["material_ref"]] = pos
                changed[result["material_ref"]] = pos
        elif kind == "read_attribution" and row["actor"] == actor:
            for pin in row["hypothesis_refs"]:
                changed[pin.partition("@")[0]] = pos
        elif kind in {"material_delivered", "delivery"} and row["actor"] == actor:
            # A message's source citations do not confer delivery of the raw evidence.
            pins = row["refs"] if kind == "material_delivered" else (
                pin for refs in row["references"].values() for pin in refs
                if pin.startswith(("hyp:", "claim:", "topology:"))
            )
            for pin in pins:
                if pin not in delivered:
                    changed[pin.partition("@")[0]] = pos
                    delivered.add(pin)
        elif kind == "cognition_committed" and row.get("task_id") == task_id and row.get("changed", True):
            payload = row["payload"]
            for item in (*payload["hypotheses"], *payload["claims"]):
                changed[item["ref"]] = pos
            for edge in payload["relations"]:
                target = edge["target"]["ref"]
                changed[target] = pos
                dependencies.setdefault(target, []).append(edge["source"]["ref"])
        elif kind == "result_proposed" and row["actor"] == actor:
            dependencies[row["ref"]] = [row["proposal"]]
            changed["finish_diagnosis"] = pos
        elif kind == "closed":
            changed[row["request_id"]] = pos

    def since(name, args, result):
        start = max(boundary, changed.get(name, 0))
        pending, seen = [args], set()
        if isinstance(result, dict):
            # For cached reads, the acquisition itself is the first execution.
            if name in OBSERVATION_READ_ACTIONS | {"read_cli"}:
                start = max(start, attachments.get(result.get("material_ref"), 0))
            elif result.get("material_ref"):
                pending.append(result["material_ref"])
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                pending.extend(value)
            elif isinstance(value, str):
                ref, mark, _ = value.partition("@")
                if mark and ref in aliases:
                    ref = aliases[ref]
                elif ":" not in value and value not in dependencies and value not in changed:
                    continue
                if ref not in seen:
                    seen.add(ref)
                    start = max(start, changed.get(ref, 0))
                    pending.extend(dependencies.get(ref, ()))
        return start

    def outcome(event):
        if event["outcome"] == "REJECTED":
            return rejection_signature(event), False
        name, result = event["name"], action_result(event)
        fresh = False
        if name in COGNITION_WRITE_EVENTS and (name != "record_claims" or
                "cognition_changed" in (event.get("runtime_facts") or {})):
            changed = (event.get("runtime_facts") or {}).get("cognition_changed", False)
            assert type(changed) is bool
            return (event["outcome"], changed), changed
        if isinstance(result, dict):
            if name in OBSERVATION_READ_ACTIONS | {"read_cli"}:
                fresh = ("text" in result or result.get("raw_delivery") == "ATTACHED"
                         or bool(result.get("physical_reads")))
                if result.get("_redelivered", name == "read_observation" and result.get("reused")):
                    fresh = False
                if result.get("material_ref") and (name in OBSERVATION_READ_ACTIONS or
                        result.get("raw_delivery") in {"ATTACHED", "ALREADY_VISIBLE"}):
                    result = {key: result.get(key) for key in (
                        "material_ref", "observation_id", "stream", "start_byte", "end_byte",
                        "cli_status", "error_code", "evidence_refs",
                    )}
                else:
                    result = {k: v for k, v in result.items() if k not in {
                        "request", "adapter_calls", "physical_reads", "reused", "text",
                        "_archive_digest", "_archive_stamp",
                    }}
            elif name in TOPOLOGY_WRITE_EVENTS:
                fresh = (event.get("runtime_facts") or {}).get("topology_changed") is True
            elif name in COGNITION_WRITE_EVENTS:
                fresh = result.get("status") not in {"REJECTED", "UNCHANGED", "FAILED"}
            elif name in OBSERVATION_SEARCH_ACTIONS | {"query_topology"}:
                ignored = {"reused_result"}
                result = {k: v for k, v in result.items() if k not in ignored}
                if result.get("status") == "REUSED_QUERY":
                    result["status"] = "OK"
        signature = (event["outcome"], event.get("reason_code"), event.get("detail"),
                     event.get("guidance"), result)
        return signature, fresh

    # Match each latest outcome independently. Only a complete round can establish
    # that an action changed results: siblings may have different admission outcomes.
    counts, latest, stopped = {}, {}, set()
    last_round = {}
    tools = {event["name"] for event in history[-1][1]}
    for offset, (reply, events) in enumerate(reversed(history)):
        seen = set()
        calls = reply.get("tool_calls", ())
        if not offset and len(calls) != len(events):
            return
        if not read_rounds and offset and not latest.keys() - stopped:
            break
        for i in reversed(range(len(calls))):
            call = calls[i]
            if read_rounds and call["function"]["name"] != "read_observation":
                continue
            if not read_rounds and offset and call["function"]["name"] not in tools:
                continue
            key, args = action_identity(call)
            if (not rejection_rounds and key[0] == "request" and i < len(events)
                    and isinstance(args, dict)):
                issue = next(iter(events[i].get("detail") or ()), {})
                if events[i]["outcome"] == "REJECTED" and issue.get("reference"):
                    # Changing unrelated arguments cannot repair the same rejected reference.
                    key = ("request", args.get("receiver"), issue["field_path"], issue["reference"])
            if (not rejection_rounds and key[0] == "request" and i < len(events)
                    and events[i].get("request_id")):
                # The accepted ID captures exact bindings and changes on reopening.
                key = ("request", events[i]["request_id"])
            identity = key
            seen.add(identity)
            if i >= len(events) or events[i]["name"] != key[0]:
                if read_rounds:
                    stopped.add(key)
                continue
            event = events[i]
            signature, fresh = outcome(event)
            if not read_rounds:
                if event["outcome"] == "REJECTED":
                    # A protective receipt retains detail/result but replaces code and guidance.
                    marker = (*identity, (REPEATED_DENIAL, signature[-1]))
                    key = (marker if event.get("reason_code") == REPEATED_DENIAL or marker in latest
                           else (*identity, signature))
                else:
                    key = (*identity, dumps(signature, sort_keys=True))
            if key in stopped or (not read_rounds and offset and key not in latest):
                continue
            # A Host block preserves the streak but supplies neither a result nor a vote.
            if event.get("reason_code") == REPEATED_DENIAL:
                latest.setdefault(key, (call, None, None, 0))
                counts.setdefault(key, 0)
                last_round[key] = offset
                continue
            if read_rounds:
                result = action_result(event) or {}
                signature = (signature, result.get("status"), result.get("_archive_digest"),
                             result.get("_source_digest"), result.get("_archive_stamp"),
                             result.get("_redelivered"), result.get("window_truncated"),
                             result.get("continuation"))
            if key not in latest or latest[key][1] is None:
                if fresh or (
                    key[0] in ACTIONS and key[0] != "request" and event["outcome"] == "ACCEPTED"
                ):
                    stopped.add(key)
                    continue
                if key in latest:
                    call = latest[key][0]
                latest[key] = call, event, signature, since(
                    key[0], args, action_result(event),
                )
                counts[key] = 0
            _, _, expected, start = latest[key]
            pos = positions.get((event["turn"], event.get("ordinal", i)), 0)
            if signature != expected or pos < start:
                stopped.add(key)
                continue
            if occurrences is not None:
                occurrences.setdefault(key, []).append((event["turn"], event.get("ordinal", i)))
            if not (read_rounds or rejection_rounds) or last_round.get(key) != offset:
                counts[key] += 1
                last_round[key] = offset
            if fresh:
                stopped.add(key)
        if not read_rounds:
            for key in latest.keys() - stopped:
                if (rejection_rounds or key[:-1] in seen) and last_round.get(key) != offset:
                    stopped.add(key)

    for key in reversed(latest):
        if counts[key] >= 2:
            call, event, _, _ = latest[key]
            # Protected turns extend the consecutive interval, not the real call count.
            if rejection_rounds:
                yield key[:-1], call, event, last_round[key] + 1
            else:
                yield key, call, event, counts[key]


def repetition_feedback(history, *, journal=(), actor=None, task_id=None, execution=None,
                        cognition_ids=None):
    """Count equivalent executions of the latest actions without inferring cognitive progress."""
    notices = []
    occurrences = {}
    for key, call, event, count in repeated_actions(
        history, journal=journal, actor=actor, task_id=task_id, execution=execution,
        cognition_ids=cognition_ids, occurrences=occurrences,
    ):
        name, status = key[0], event["outcome"]
        result = action_result(event)
        result = result if isinstance(result, dict) else {}
        detail = next(iter(event.get("detail") or ()), {})
        if name == "read_observation" and result.get("errors"):
            detail = result["errors"][0]
        if name in TOPOLOGY_WRITE_EVENTS:
            detail = next(iter(result.get("errors", ())), next(
                (row for row in result.get("operations", ()) if row.get("code")), detail,
            ))
        code = event.get("reason_code") or detail.get("code") or result.get("error_code")
        notice = {"tool": name, "last_tool_call_id": call["id"], "count": count, "count_unit": "calls",
                  "outcome": status, "status": result.get("status", status)}
        if (status == "EXECUTED" and "status" in event
                and not isinstance(event.get("result"), dict)):
            # Some legacy receipts carry the operation status on the event itself.
            notice["status"] = event["status"]
        if result.get("status") == "ALL_OBSERVATION_TEXT_DELIVERED":
            notice.update(new_material=False, reason="No unseen capture text remains.",
                          guidance="Use the delivered text or specify a range to restore it.")
        elif result.get("_redelivered"):
            notice.update(new_material=False, reason="Previously delivered bytes returned again.")
            if result.get("window_truncated") and result.get("continuation"):
                notice["guidance"] = "Use continuation for the rest of the requested range."
        elif "ALREADY_VISIBLE" in (result.get("raw_delivery"), result.get("status")):
            first_window = result.get("raw_delivery") == "ALREADY_VISIBLE"
            notice.update(
                status="ALREADY_VISIBLE", new_material=False,
                reason=("The first window was already visible when requested. No new text or observation."
                        if first_window else
                        "The same material is already visible. No new text or observation."),
            )
        elif name == "request" and status == "ACCEPTED":
            notice.update(reason="Equivalent REQUEST accepted again.")
            if event.get("reused"):
                notice.update(
                    request_id=event["request_id"], delivery_status=event["delivery_status"],
                    reason="Reused the open REQUEST. No new message was queued.",
                )
        elif code or status in {"REJECTED", "FAILED"} or result.get("status") in {
            "REJECTED", "FAILED", "READ_FAILED"
        }:
            notice.update(reason="The same error remains unresolved. No new successful result.",
                          reason_code=code or result.get("status", status))
            if status == "REJECTED":
                notice["new_material"] = False
            for field in ("field_path", "repair"):
                if field in detail:
                    notice[field] = detail[field]
            if "path" in detail:
                notice["field_path"] = detail["path"]
            if "field" in detail:
                notice["field_path"] = detail["field"]
            if path := notice.get("field_path"):
                notice.setdefault("repair", path)
                notice["reason"] = f"The same error remains at {path}. Check this field first."
            if detail.get("code") == "END_OF_OBSERVATION":
                notice.update(reason_code="END_OF_OBSERVATION", new_material=False,
                              reason="This capture has no content beyond the requested start.")
            if detail.get("open_requests") == []:
                notice.update(repair="communication", reason="No open request for this reply.")
            if name == "read_cli" and detail.get("allowed_commands"):
                notice["reason"] = (
                    "Changing purpose cannot change replay availability. Compare the denied "
                    "command with allowed_commands."
                )
            advice = (detail.get("guidance") or detail.get("next_step") or detail.get("detail")
                      or event.get("guidance") or detail.get("message"))
            if name == "finish_diagnosis" and (detail.get("repair") in {"Result", "reasoning"} or code in {
                "DIAGNOSIS_BASIS_NOT_DELIVERED", "CTBENCH_ANSWER_FIELDS",
            }):
                notice.update(
                    repair=detail.get("repair", "Result"),
                    reason="The Result is unchanged. Repeating finish_diagnosis cannot repair this error.",
                )
                if not detail.get("repair"):
                    advice = "Correct the field with save_diagnosis and select the new Result."
            if advice:
                notice["guidance"] = advice
            elif detail.get("reason"):
                notice["guidance"] = "See the admission reason and commands in the tool response."
        elif name == "save_diagnosis" and notice["status"] == "UNCHANGED":
            notice.update(
                reason="This diagnosis result is already saved.",
                guidance="Reuse the saved Result ID. If the diagnosis is ready to close, "
                         "use finish_diagnosis in a separate turn.",
            )
        else:
            notice.update(reason="Same execution result. No distinct result recorded.")
        if result.get("cli_status"):
            notice["cli_status"] = result["cli_status"]
        if status == "REJECTED":
            if name == "read_cli" and detail.get("device") and code == "COMMAND_FAMILY_DENIED":
                # Only echo short public command names, never free-form operands or purposes.
                _, args = action_identity(call)
                device, command = detail["device"], args.get("command", "")
                if fullmatch(r"[a-zA-Z0-9_.:-]{1,64}", device):
                    notice["arguments"] = {"device": device}
                    if fullmatch(
                        r"(?i)(display|show) (clock|version|interfaces?|ip|route|arp|lldp|bgp|ospf|vlan)"
                        r"|ip (addr|route|link)", command,
                    ):
                        notice["arguments"]["command"] = command
            model = {
                "read_observation": ReadObservation, "search_observations": SearchObservations,
                "record_evidence": RecordEvidence, "inspect_evidence": InspectEvidenceAction,
            }.get(name)
            if model:
                try:
                    proposal = model.model_validate_json(call["function"]["arguments"])
                except ValidationError:
                    pass
                else:
                    target = proposal.model_dump(
                        mode="json", exclude_none=True,
                        include={"observation", "observations", "observation_id", "ref",
                                 "lines", "byte_range"},
                    )
                    if len(dumps(target)) <= 256:
                        notice["arguments"] = target
            if issue := protocol_rejection(event):
                notice.pop("arguments", None)
                notice.update(guidance=issue["message"], repair=issue["field_path"],
                              field_path=issue["field_path"],
                              reason="Repeated malformed tool arguments.")
            # Keep the existing advisory occurrence count, but escalate by distinct turns.
            turns = {turn for turn, _ in occurrences[key]}
            if len(turns) >= STALL_ROUNDS and (
                event["turn"] != history[-1][1][0]["turn"]  # Latest call was blocked.
                or all(rows and rows[0]["turn"] in turns for _, rows in history[-STALL_ROUNDS:])
            ):
                notice["guidance"] = (
                    "Stop repeating this request. " + notice.get("guidance", "")
                ).strip()
        notices.append(notice)
    if not notices:
        return None
    if len(notices) == 1:
        return {"kind": "REPEATED_TOOL_ACTION", **notices[0]}
    return {"kind": "REPEATED_TOOL_BATCH", "actions": notices}
