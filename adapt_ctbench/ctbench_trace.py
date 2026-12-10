"""Opt-in ADAPT CTBench observation. Events are measured, not reconstructed."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import logging
import re
from time import perf_counter

logger = logging.getLogger(__name__)
_active = ContextVar("ctbench_trace", default=None)
_node = ContextVar("ctbench_trace_node", default=(None, None))
SECRET = re.compile(r"(?i)\b(?:password|passwd|secret|passphrase|community|credential|api[_ -]?key|private[_ -]?key|authorization|bearer|cipher)\b|\bsk-[a-z0-9_-]{12,}")


def safe(value, limit=600):
    """Bound display text and omit lines that might contain credentials."""
    return "\n".join("[redacted]" if SECRET.search(s) else s for s in str(value).splitlines())[:limit]


class Trace:
    def __init__(self):
        self.events = []
        self.directory = None
        self.journal = None
        self.run_id = None
        self.started = perf_counter()

    def bind(self, directory, run_id, *, question, max_steps):
        self.directory = directory
        self.run_id = run_id
        self.journal = (directory / "diagnosis_trace.jsonl").open("x", encoding="utf-8")
        self.emit("diagnosis_started", question=question, max_steps=max_steps, device_mode="offline_replay")

    def emit(self, kind, **data):
        if not self.journal:
            return
        node, step = _node.get()
        event = {"kind": kind, "recorded_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                 "payload": {"seq": len(self.events) + 1, "elapsed_ms": round((perf_counter()-self.started)*1000, 3),
                             "node": node, "step": step, **data}}
        try:
            self.journal.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
            self.journal.flush()
        except OSError:
            logger.warning("CTBench trace journal write failed", exc_info=True)
            self.journal.close()
            self.journal = None
        self.events.append(event)

    def finalize(self, *, exit_code=None, exception=None):
        if not self.directory:
            return
        self.emit("diagnosis_stopped", exit_code=exit_code, error_type=exception, wall_ms=round((perf_counter()-self.started)*1000, 3))
        if self.journal:
            self.journal.close()
            self.journal = None
        counts = dict(Counter(e["kind"] for e in self.events))
        doc = {"case_id": self.run_id, "status": "COMPLETED" if exit_code == 0 and not exception else "FAILED",
               "trace_schema": "adapt_ctbench_runtime_v1", "event_counts": counts,
               "notes": ["UTC timestamps were recorded at the observation point during this run.",
                         "ADAPT action analysis and summary are model outputs, not independent verification.",
                         "Model spans time logical agent calls, not individual HTTP requests/retries. No prompts, credentials, or raw CLI output are included.",
                         "Replay identifiers link to returned captures; they are not model citations."],
               "diagnosis_trace": self.events}
        with (self.directory / "diagnosis_trace.json").open("x", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        scored = next((e["payload"] for e in reversed(self.events) if e["kind"]=="ctbench_scored"), {})
        lines = ["# ADAPT CTBench runtime trace", "", f"Run: {self.run_id}", f"Status: {doc['status']}", f"Events: {len(self.events)}"]
        if scored:
            lines += [f"Strict local F1: {scored['f1']}", f"Final answers: {', '.join(scored['predicted']) or '(none)'}"]
        lines += ["", "| UTC | Step | Event | Detail |", "|---|---:|---|---|"]
        for e in self.events:
            p=e["payload"]
            detail = p.get("next_action_reason") or p.get("role") or p.get("node") or ""
            if e["kind"]=="replay_returned":
                detail = f"{p.get('requested_device')} :: {p.get('command')} [{p.get('status')}]"
            elif e["kind"]=="route_decision":
                detail = f"{p.get('goto')}: {detail}"
            elif e["kind"]=="diagnosis_completed":
                detail = f"{p.get('resolution_status')}: {p.get('root_cause')}"
            detail = safe(detail, 250).replace("|", r"\|").replace("\n", " ")
            lines.append(f"| {e['recorded_at']} | {p['step'] or ''} | {e['kind']} | {detail} |")
        with (self.directory / "diagnosis_trace.md").open("x", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        logger.info("CTBench runtime trace: %s", self.directory / "diagnosis_trace.json")


@contextmanager
def use_trace(trace):
    token = _active.set(trace)
    try:
        yield
    finally:
        _active.reset(token)


def emit(kind, **fields):
    trace = _active.get()
    if trace is not None:
        trace.emit(kind, **fields)


@contextmanager
def model_observation(role):
    trace = _active.get()
    if trace is None:
        yield
        return
    start = perf_counter()
    trace.emit("model_started", role=role)
    try:
        yield
    except BaseException as exc:
        trace.emit("model_finished", role=role, outcome="error", error_type=type(exc).__name__,
                   duration_ms=round((perf_counter()-start)*1000, 3))
        raise
    else:
        trace.emit("model_finished", role=role, outcome="returned",
                   duration_ms=round((perf_counter()-start)*1000, 3))


def plan(items):
    return [{"action_type": safe(getattr(s, "action_type", "")),
             "description": safe(getattr(s, "description", "")),
             "commands": [safe(c) for c in (getattr(s, "commands", None) or [])]}
            for s in (items or [])]


def observe_node(name):
    def decorate(fn):
        @wraps(fn)
        async def wrapped(state, *args, **kwargs):
            trace = _active.get()
            if trace is None:
                return await fn(state, *args, **kwargs)
            step = state.get("current_step_index", 0)+1 if name in {"action_executor", "action_analyzer"} else None
            token = _node.set((name, step))
            started = perf_counter()
            trace.emit("node_started")
            try:
                result = await fn(state, *args, **kwargs)
                update = result if isinstance(result, dict) else (getattr(result, "update", None) or {})
                current = update.get("current_step") or state.get("current_step")
                report = getattr(current, "analysis_report", None)
                if name=="action_planner":
                    trace.emit("action_plan_created", actions=plan(update.get("action_plan")))
                elif name=="action_router":
                    dispatch_index = update.get("current_step_index")
                    trace.emit("route_decision", goto=getattr(result, "goto", None),
                               dispatched_step=dispatch_index+1 if isinstance(dispatch_index, int) else None,
                               next_action_type=getattr(report, "next_action_type", None),
                               next_action_reason=safe(getattr(report, "next_action_reason", "") or ""))
                elif name=="action_analyzer" and report:
                    trace.emit("step_analysis", next_action_type=report.next_action_type,
                               next_action_reason=safe(report.next_action_reason),
                               findings=[safe(x) for x in (report.findings or [])],
                               replanned_actions=plan(report.updated_action_plan_remaining))
                trace.emit("node_finished", outcome="returned", duration_ms=round((perf_counter()-started)*1000, 3))
                return result
            except BaseException as exc:
                trace.emit("node_finished", outcome="error", error_type=type(exc).__name__,
                           duration_ms=round((perf_counter()-started)*1000, 3))
                raise
            finally:
                _node.reset(token)
        return wrapped
    return decorate


def observe_replay(resolve, device, command):
    trace = _active.get()
    if trace is None:
        return resolve(device, command)
    # Pair requests and outcomes explicitly, even if the clock has equal ticks.
    replay_id=f"replay:{len(trace.events)+1}"
    start = perf_counter()
    trace.emit("replay_requested", replay_id=replay_id, requested_device=safe(device), command=safe(command))
    try:
        result = resolve(device, command)
    except BaseException as exc:
        trace.emit("replay_failed", replay_id=replay_id, error_type=type(exc).__name__,
                   duration_ms=round((perf_counter()-start)*1000, 3))
        raise
    raw = result.raw_output.encode("utf-8")
    trace.emit("replay_returned", replay_id=replay_id,
               requested_device=safe(result.requested_device), actual_device=safe(result.actual_device) if result.actual_device else None,
               command=safe(result.requested_command), canonical_command=safe(result.canonical_command) if result.canonical_command else None,
               status=result.status, capture_found=result.capture_found, stdout_bytes=len(raw),
               stdout_sha256=hashlib.sha256(raw).hexdigest(),
               duration_ms=round((perf_counter()-start)*1000, 3))
    return result
