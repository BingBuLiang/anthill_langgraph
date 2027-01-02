"""PoS over completed DSH decisions, scoped to one active SDK assignment."""

from collections import deque
from dataclasses import asdict
from hashlib import sha256
from json import dumps

from anthill.context.pos_wink import (
    EARLY_STAGNATION,
    MIN_WINDOW,
    WINDOW,
    Receipt,
    Sample,
    World,
    repeated_unchanged_evidence,
    score,
    short_repeat,
    stalled_investigation,
)
from anthill.host.legacy_contract import diagnostic_progress, lookup_key, recovery_progress
from anthill.tools.feedback import action_result


def _digest(value):
    return sha256(dumps(value, sort_keys=True).encode()).hexdigest()


def _identity(name, args, event):
    result = action_result(event) or {}
    facts = event.get("runtime_facts") or {}
    status = result.get("status")
    if event["outcome"] != "EXECUTED":
        return None
    if name == "bash":
        if (status != "COMPLETED" or result.get("truncated") or result.get("timed_out")
                or not result.get("snapshot_id") or not isinstance(result.get("output"), str)
                or facts.get("stdout") != sha256(result["output"].encode()).hexdigest()
                or facts.get("stderr") != sha256(b"").hexdigest()
                or result.get("exit_code") not in (0, 1)):
            return None
        # Matching empty outputs alone say nothing about which scope was checked.
        empty = not result["output"]
        return ("bash", result["snapshot_id"], facts.get("evidence_digest"),
                facts.get("accessed"), facts["stdout"], result["exit_code"],
                args.get("command") if empty else None)
    if name == "read_evidence" and status == "SUCCEEDED" and facts.get("_archive_digest"):
        return (name, result["evidence_id"], facts["_archive_digest"],
                facts["start_byte"], facts["end_byte"])
    if status == "FAILED" and result.get("errors"):
        return (name, args, [e.get("path") for e in result["errors"] if isinstance(e, dict)])
    if name == "record_evidence":
        if status != "UNCHANGED" or not result.get("evidence_refs"):
            return None
        return (name, sorted(item["ref"] for item in result["evidence_refs"]))
    if diagnostic_progress(event) is False:
        return (name, args, status)
    key = lookup_key({"function": {"name": name, "arguments": dumps(args)}}, event)
    if key:
        return (name, key[1].hex())
    return None


class HarnessWink:
    def __init__(self):
        self.reset()

    def reset(self):
        self.investigations = deque(maxlen=WINDOW)
        self.samples = deque(maxlen=WINDOW)
        self.seen = set()
        self.previous = ()
        self.registrations = ()

    def evaluate(self, calls, events, *, pending, verifier):
        if any(recovery_progress(event) for event in events):
            self.reset()
            return dict(valid=0, last_sample="CONFIRMED_PROGRESS")
        rows = []
        registrations = []
        material = False
        for (name, args, _), event in zip(calls, events, strict=True):
            identity = _identity(name, args, event)
            if identity is None:
                self.reset()
                return dict(valid=0, last_sample="UNKNOWN")
            key = _digest(identity)
            repeated = key in self.seen
            rows.append(Receipt(key, (name, key), repeat=repeated))
            if name == "record_evidence" and diagnostic_progress(event) is False:
                registrations.append(key)
            elif (not repeated and diagnostic_progress(event) is None
                  and action_result(event).get("status") != "FAILED"):
                material |= name != "bash" or bool(event["runtime_facts"]["nonempty"])

        targets = frozenset(r.identity for r in rows)
        tools = frozenset(r.result[0] for r in rows)
        if verifier:
            if tools <= {"bash", "read_evidence", "query_topology"}:
                self.investigations.append((pending, targets, targets & self.seen))
            else:
                self.investigations.clear()
        self.seen.update(targets)
        # Observe the receipt state, not a reconstructed legacy projection. The
        # action dimension tracks persistent tool use, the focus tracks its results.
        focus = World(targets, pending, frozenset())
        commands = frozenset(_digest(args["command"]) for name, args, _ in calls if name == "bash")
        full = World(targets, pending, commands or tools)
        self.samples.append(Sample(full, focus, pending, tools, int(material)))
        result = score(self.samples, minimum=MIN_WINDOW)
        mark = asdict(result)
        mark["last_sample"] = "CONFIRMED_PROGRESS" if material else "CONFIRMED_IDLE"
        if len(registrations) != len(rows):
            registrations = []
        if repeated_unchanged_evidence(self.registrations, registrations):
            mark["trigger"] = "repeated_unchanged_evidence"
        elif not material and short_repeat(self.previous, rows):
            mark["trigger"] = "short_repeat"
        elif (result.pattern and not material and not self.samples[-2].progress
              and all(r.repeat for r in rows)
              and (result.valid == WINDOW or result.s >= EARLY_STAGNATION)):
            mark["trigger"] = result.pattern
        elif verifier and not material and stalled_investigation(list(self.investigations)):
            mark["trigger"] = "stalled_investigation"
        self.previous = rows
        self.registrations = registrations
        return mark
