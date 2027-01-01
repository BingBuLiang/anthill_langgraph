"""Project current Runtime journals into replay steps without launching a Case."""

import json
from collections import Counter

from anthill.context.messages import message_view
from anthill.entrypoints.presentation import present_case
from anthill.evidence.raw_outputs import RawOutputError
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from .events import ROLES
from .parser import attach_request, dsh_request, sdk
from .runtime_changes import project


def attempts(reply):
    for tool in (reply or {}).get("tool_calls") or []:
        fn = tool["function"]
        args = fn["arguments"]
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        yield dict(name=fn["name"], args=args, id=tool.get("id"))


def action_result(raw):
    feedback = raw.get("feedback")
    return feedback if isinstance(feedback, dict) else raw.get("result")


def normalize(tx, case_id, trace, sdk_root):
    instances = tx.instances(case_id)
    rounds = Counter()
    calls, messages = {}, {}
    actor_turns = {}
    requests = 0
    sdk_indices = {}
    for step, raw in enumerate(trace, 1):
        kind = raw["kind"]
        p = raw.get("payload", raw)
        actor = raw.get("actor") or p.get("actor")
        turn = raw.get("turn") or p.get("turn")
        if kind == "cognition_committed":
            actor = p["producer"]["instance_handle"]
            turn = p["invocation"]
        if kind == "invoked":
            actor_turns[actor] = turn
            rounds[actor] += 1
            calls[turn] = (len(calls) + 1, rounds[actor], actor)
        # Tool side effects can omit the turn. Terminal cleanup is not a tool call.
        if not turn and kind in ("sent", "closed", "result_proposed"):
            if raw.get("reason_code") != "CASE_TERMINAL":
                turn = actor_turns.get(actor)
        index, number, owner = calls.get(turn, (None, 0, None))
        actor = actor or owner
        role = instances.get(actor, {}).get("capability")
        e = dict(
            step=step,
            kind=kind,
            raw=raw,
            time=raw.get("recorded_at", ""),
            agent=actor or "Host",
            role=ROLES.get(role, role),
            task_id=instances.get(actor, {}).get("task_id"),
            call=index,
            turn=number,
            result=raw.get("reason_code") or raw.get("outcome", ""),
            changes=[],
        )
        if kind == "provider_request":
            requests += 1
            req = sdk(sdk_root, requests, "request") if sdk_root else None
            if sdk_root and not req:
                req = dsh_request(sdk_root, requests, actor, p.get("wire_sha256"))
            attach_request(e, req, p.get("wire_sha256"))
            if "audit" in e:
                sdk_indices[turn, p.get("attempt"), p["wire_sha256"]] = requests
        if kind == "provider_response":
            # DSH journals accounting just before the corresponding invocation.
            if step >= 4 and p.get("usage_tokens") is None:
                invocation, request = trace[step - 3 : step - 1]
                meter_step = step - 3
                while meter_step > 1 and trace[meter_step - 1]["kind"] == "topology_archived":
                    meter_step -= 1
                meter = trace[meter_step - 1]
                if (
                    meter["kind"] == "harness_request"
                    and meter.get("actor") == actor
                    and meter.get("simulated") is False
                    and not meter.get("compact")
                    and invocation["kind"] == "invoked"
                    and invocation.get("actor") == actor
                    and invocation.get("turn") == turn
                    and request["kind"] == "provider_request"
                    and request["payload"].get("turn") == turn
                    and p.get("wire_sha256")
                    and request["payload"].get("wire_sha256") == p["wire_sha256"]
                ):
                    incoming, outgoing = meter["input_tokens"], meter["output_tokens"]
                    e["usage"] = dict(prompt_tokens=incoming, completion_tokens=outgoing,
                                      total_tokens=incoming + outgoing)
                    e["meter_step"] = meter_step
            sequence = sdk_indices.get((turn, p.get("attempt"), p.get("wire_sha256")))
            if sequence is not None:
                sample = sdk(sdk_root, sequence, "response") or {}
                usage = (sample.get("body") or {}).get("usage") or {}
                if (
                    usage
                    and usage.get("total_tokens") == p.get("usage_tokens")
                    and usage.get("prompt_tokens") == p.get("prompt_tokens")
                ):
                    e["usage"] = usage
        if kind in ("response", "action"):
            reply = tx.turn(case_id, turn)[1]
            tools = list(attempts(reply))
            if kind == "response" and reply:
                e.update(response=reply, attempts=tools)
            if kind == "action":
                ordinal = raw["ordinal"]
                if 0 <= ordinal < len(tools) and tools[ordinal]["name"] == raw["name"]:
                    e["tool"] = tools[ordinal]
                result = action_result(raw)
                facts = raw.get("runtime_facts") or {}
                if raw["name"] in ("save_diagnosis", "finish_diagnosis", "finish"):
                    e["submission"] = raw["outcome"]
                if isinstance(result, dict):
                    status = result.get("status") or result.get("command_status")
                    if status:
                        e["result"] = status
                    oid = result.get("observation_id") or facts.get("observation_id")
                    args = (e.get("tool") or {}).get("args") or {}
                    if raw["name"] == "read_cli" and result.get("observation_id"):
                        request = result.get("request") or args
                        e["read"] = [request.get("device"), request.get("command")]
                        e["observation_id"] = oid
                        physical = facts.get("physical_reads", result.get("physical_reads", 0))
                        e["physical"] = physical or 0
                    elif raw["name"] == "read_observation":
                        e["observation_id"] = oid
                    elif raw["name"] == "read_evidence":
                        e["read"] = [result.get("device"), result.get("command")]
                        e["observation_id"] = oid
                        e["evidence_id"] = result.get("evidence_id")
                    elif raw["name"] == "record_evidence":
                        e["observation_id"] = args.get("observation_id")
                if facts:
                    e["runtime_facts"] = facts
        if raw.get("outcome") in ("REJECTED", "FAILED") or e["result"] == "FAILED":
            e["failure"] = e["result"]
        if kind in ("sent", "closed") and raw.get("message_id"):
            msg = tx.message(case_id, raw["message_id"], include_basis=True)
            messages[step] = msg
            e["mail"] = message_view(msg)
            e["message"] = [
                msg["primitive"],
                msg["sender"], msg["receiver"],
            ]
        if kind == "delivery":
            e["receipts"] = [s for s in raw["confirmed"] if s in messages]
        yield e


def build_runtime(db_path, case_id, *, sdk_root=None):
    store = SQLiteDomainStore(db_path.resolve(), read_only=True)
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        trace = tx.diagnosis_events(case_id)
        if not any(x["kind"] in {"finished", "stopped"} for x in trace):
            raise ValueError("No terminal diagnosis checkpoint")
        events = list(normalize(tx, case_id, trace, sdk_root))
        output = store.raw_outputs(case_id)
        notes = []
        observations = {}
        for obs in tx.observations(case_id):
            row = obs.model_dump(mode="json")
            acquisition = tx.acquisition(case_id, obs.observation_id)
            if acquisition and acquisition.executor == "ctbench-workspace":
                prefix, _, tail = acquisition.acquisition_id.partition(":")
                snapshot, _, path = tail.partition(":")
                if prefix == "ctbench-workspace" and snapshot and path:
                    row.update(snapshot_id=snapshot, workspace_path=path)
            row["streams"] = {}
            for ref in obs.outputs:
                if ref.stream not in ("stdout", "stderr"):
                    continue
                try:
                    data = (
                        output.read_capture(ref.digest, ref.captured_bytes, account=lambda _: None)
                        if ref.captured_bytes
                        else b""
                    )
                    row["streams"][ref.stream] = data.decode()
                except (OSError, RawOutputError, UnicodeError):
                    notes.append(f"{obs.observation_id} {ref.stream} 原文缺失或校验失败")
            observations[obs.observation_id] = row
        spans = {s.span_id: s for s in tx.spans(case_id, limit=-1)}
        project(case_id, events, observations, spans, notes)
        terminal = next(e for e in reversed(events) if e["kind"] in ("finished", "stopped"))
        if case.diagnosis_result:
            result = case.diagnosis_result
            terminal["final"] = result.model_dump(mode="json")
            terminal["decision"] = result.diagnostic_decision
            terminal["answer"], error = present_case(case, terminal)
            if error:
                notes.append("最终结果未能呈现，详见原始提交")
    missing = sum(e["kind"] == "provider_request" and "request" not in e for e in events)
    if missing:
        notes.append(f"{missing} 次请求无可核对的 SDK 正文，保留请求元数据和持久化模型回复。")
    return dict(runtime=True, name=case_id, question=case.task.question, events=events, notes=notes)
