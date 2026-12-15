"""Project current Runtime journals into replay steps without launching a Case."""

import json
from collections import Counter, defaultdict

from anthill.entrypoints.presentation import render_diagnosis_result
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.raw_outputs import RawOutputError

from .events import ROLES
from .parser import attach_request, sdk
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


def normalize(tx, case_id, trace, sdk_root):
    rounds = Counter()
    calls, messages = {}, {}
    current = None
    requests = 0
    request = None
    for step, raw in enumerate(trace, 1):
        kind = raw["kind"]
        p = raw.get("payload", raw)
        actor = raw.get("actor") or p.get("actor")
        if kind == "invoked":
            current = raw["turn"]
            rounds[actor] += 1
            calls[current] = (len(calls) + 1, rounds[actor], actor)
        turn = raw.get("turn", current)
        index, number, owner = calls.get(turn, (None, 0, None))
        actor = actor or owner
        e = dict(
            step=step,
            kind=kind,
            raw=raw,
            time=raw.get("recorded_at", ""),
            agent=ROLES.get(actor, actor or "Host"),
            call=index,
            turn=number,
            result=raw.get("reason_code") or raw.get("outcome", ""),
            changes=[],
        )
        if kind == "provider_request":
            requests += 1
            req = sdk(sdk_root, requests, "request") if sdk_root else None
            attach_request(e, req, p.get("wire_sha256"))
            request = e
        if kind == "provider_response" and request and request["call"] == index:
            if sdk_root and request.get("audit", {}).get("body_sha256") == p.get("wire_sha256"):
                sample = sdk(sdk_root, requests, "response") or {}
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
                result = raw.get("result")
                if raw["name"] in ("save_diagnosis", "finish"):
                    e["submission"] = raw["outcome"]
                if isinstance(result, dict):
                    e["result"] = result.get("status") or e["result"]
                    if raw["name"] in ("read_cli", "read_network_state") and result.get(
                        "observation_id"
                    ):
                        request = result.get("request") or {}
                        e["read"] = [request.get("device"), request.get("args", {}).get("command")]
                        e["physical"] = result.get("physical_reads", 0)
        if raw.get("outcome") in ("REJECTED", "FAILED") or e["result"] == "FAILED":
            e["failure"] = e["result"]
        if kind in ("sent", "closed") and raw.get("message_id"):
            msg = tx.message(case_id, raw["message_id"], include_basis=True)
            messages[step] = msg
            e["mail"] = msg
            e["message"] = [
                msg["primitive"],
                *[ROLES.get(msg[k], msg[k]) for k in ("sender", "receiver")],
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
            row["streams"] = {}
            for ref in obs.raw_output_refs:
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
        evidence = defaultdict(list)
        for record in tx.evidence(case_id):
            evidence[record.observation_id].append(record.model_dump(mode="json"))
        spans = {s.span_id: s for s in tx.spans(case_id, limit=-1)}
        project(case_id, events, observations, evidence, spans, notes)
        terminal = next(e for e in reversed(events) if e["kind"] in ("finished", "stopped"))
        if case.diagnosis_result:
            result = case.diagnosis_result
            terminal["final"] = result.model_dump(mode="json")
            terminal["decision"] = result.diagnostic_decision
            try:
                terminal["answer"] = render_diagnosis_result(result, case.task.output_spec)
            except (ValueError, TypeError):
                notes.append("最终结果未能呈现，详见原始提交")
        if tx.case_invalidations(case_id):
            notes.append("存在证据失效记录，时间线只展示创建历史，不判定当前适用性。")
    missing = sum(e["kind"] == "provider_request" and "request" not in e for e in events)
    if missing:
        notes.append(f"{missing} 次请求无可核对的 SDK 正文，保留请求元数据和持久化模型回复。")
    return dict(runtime=True, name=case_id, question=case.task.question, events=events, notes=notes)
