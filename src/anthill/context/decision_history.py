"""Read-only M2-A reconstruction. No projection, capacity decision or model request."""

from dataclasses import dataclass, replace
from functools import cache
from typing import Literal

from anthill.host.history import VERIFIER, formal_request, recipient_message, request_execution
from anthill.host.tools import native_actions

type Scope = tuple[str, str]  # Case, instance


class UnprovenHistory(ValueError):
    """The journal cannot establish a unique owner, decision or pairing."""


@dataclass(frozen=True)
class Task:
    scope: Scope
    task_id: str | None
    hypothesis_id: str | None = None
    request: str | None = None
    version: str | None = None  # Exact pin, not the current graph head.


@dataclass(frozen=True)
class Receipt:
    """Verified complete terminal receipt, bound to the original journal action."""

    ordinal: int
    call_id: str
    action_sequence: int


@dataclass(frozen=True)
class Delivery:
    """Evidence for ONE original turn in ONE confirmed actual input.

    Only verified inputs qualify. A native index, feedback pointer, material ACK or
    attempted wire alone is insufficient. Never aggregate different input attempts.
    """

    scope: Scope
    origin: str
    attempt: str
    receipts: tuple[Receipt, ...]
    content: str | None = None
    material: Literal["first", "increment", "restore", "unchanged"] | None = None
    consumption_opportunity: bool = False


@dataclass(frozen=True)
class Turn:
    task: Task
    turn: str
    sequence: int
    message: dict
    actions: tuple[dict | None, ...]
    finished: bool
    execution: str | None
    boundary: bool
    deliveries: tuple[Delivery, ...]

    @property
    def unconfirmed(self):
        confirmed = {r.ordinal for d in self.deliveries for r in d.receipts}
        return tuple(i for i in range(len(self.actions)) if i not in confirmed)

    @property
    def ready(self):
        return self.finished and not self.unconfirmed

    @property
    def jointly_delivered(self):
        """Full original content and every receipt together. Not permission to trim."""
        return bool(self.actions and self.message.get("content")) and any(
            d.content == self.message["content"] and len(d.receipts) == len(self.actions)
            for d in self.deliveries
        )


@dataclass(frozen=True)
class History:
    current: Task
    turns: tuple[Turn, ...]


def reconstruct(tx, case, actor, *, deliveries=(), boundaries=()):
    """Read one transaction. Extra boundaries name decisions first affected by
    independently established external instructions or relevant version switches.
    Missing complete receipt proofs leave the corresponding suffix protected.
    """
    boundaries = set(boundaries)
    scope = case, actor
    row = tx.instances(case)[actor]
    stable = row["hypothesis_id"]
    if (row["capability"] == VERIFIER) != bool(stable):
        raise UnprovenHistory(f"Inconsistent instance binding: {scope}")

    @cache
    def assignment(request):
        if not stable:
            return Task(scope, row["task_id"]), None
        if not request:
            raise UnprovenHistory(f"Missing active assignment: {scope}")
        pin = formal_request(tx, case, request)
        if not pin or pin.rpartition("@")[0] != stable or not pin.rpartition("@")[2]:
            raise UnprovenHistory(f"Invalid assignment: {request}")
        return Task(scope, row["task_id"], stable, request, pin), request_execution(tx, case, request)

    def binding(request, at=None):
        task, execution = assignment(request)
        if execution and execution.executor(at) != actor:
            raise UnprovenHistory(f"Invalid assignment: {request}")
        return task

    active = tx.active_request(case, actor) if stable else None
    current = binding(active) if active or not stable else Task(scope, row["task_id"], stable)
    inbox = dict(tx.confirmed(case, actor))
    seen = set()
    pending_boundary = False
    invoked = {}
    decisions: dict[str, Turn] = {}
    actions = {}
    kinds = ("invoked", "delivery", "response", "action")
    for seq, event in tx.actor_events(case, actor, kinds=kinds):
        key = event["turn"]
        kind = event["kind"]
        if event["actor"] != actor:
            raise UnprovenHistory(f"Wrong instance: {key}")
        if kind == "invoked":
            if key in invoked:
                raise UnprovenHistory(f"Duplicate invocation: {key}")
            invoked[key] = event, seq
        elif kind == "delivery":
            if key not in invoked or key in decisions:
                raise UnprovenHistory(f"Unlocated delivery: {key}")
            for number in event["confirmed"]:
                if number not in inbox:
                    raise UnprovenHistory(f"Missing confirmed notice: {number}")
                mid = inbox[number].get("message_id")
                if mid and number not in seen:
                    if recipient_message(tx, case, mid, at=number)["receiver"] != actor:
                        raise UnprovenHistory(f"Wrong message recipient: {mid}")
                    seen.add(number)
                    pending_boundary = True
        elif kind == "response":
            if key not in invoked or key in decisions:
                raise UnprovenHistory(f"Unpaired decision: {key}")
            owner, message, finished = tx.turn(case, key)
            if owner != actor or not message:
                raise UnprovenHistory(f"Invalid original response: {key}")
            calls = native_actions(message, "tool_calls" if message.get("tool_calls") else "stop")
            invocation, started = invoked[key]
            task = binding(invocation.get("bindings", {}).get("report"), started)
            execution = (invocation.get("basis") or {}).get("execution")
            decisions[key] = Turn(task, key, seq, message, (), finished, execution,
                                  pending_boundary or key in boundaries, ())
            actions[key] = [None] * len(calls)
            pending_boundary = False
        else:
            i = event["ordinal"]
            if (key not in actions or type(i) is not int or not 0 <= i < len(actions[key])
                    or actions[key][i] is not None):
                raise UnprovenHistory(f"Unpaired action: {key}/{i}")
            call = decisions[key].message["tool_calls"][i]
            if (event["name"] != call["function"]["name"]
                    or event.get("call_id", call["id"]) != call["id"]
                    or event.get("outcome") not in {"ACCEPTED", "EXECUTED", "REJECTED", "FAILED"}):
                raise UnprovenHistory(f"Invalid action: {key}/{i}")
            if (event["name"] == "report" and stable and event["outcome"] == "ACCEPTED"
                    and event.get("request_id") != decisions[key].task.request):
                raise UnprovenHistory(f"Report assignment mismatch: {key}")
            actions[key][i] = seq, event

    if any(notice.get("message_id") and n not in seen for n, notice in inbox.items()):
        raise UnprovenHistory("Unlocated formal delivery")
    for key in invoked.keys() - decisions.keys():
        owner, reply, _ = tx.turn(case, key)
        if owner != actor or reply is not None:
            raise UnprovenHistory(f"Missing response marker: {key}")
    if boundaries - decisions.keys():
        raise UnprovenHistory("Unknown boundary decision")

    proofs = {key: {} for key in decisions}
    for d in deliveries:
        key = d.origin
        if (d.scope != scope or key not in proofs or not d.attempt
                or d.attempt in proofs[key]):
            raise UnprovenHistory(f"Ambiguous input proof: {key}")
        calls = decisions[key].message.get("tool_calls", ())
        ordinals = set()
        for r in d.receipts:
            i = r.ordinal
            if (type(i) is not int or not 0 <= i < len(calls) or i in ordinals
                    or calls[i]["id"] != r.call_id or not actions[key][i]
                    or actions[key][i][0] != r.action_sequence):
                raise UnprovenHistory(f"Invalid receipt: {key}/{i}")
            ordinals.add(i)
        proofs[key][d.attempt] = d

    turns = []
    for key, decision in decisions.items():
        paired = tuple(item[1] if item else None for item in actions[key])
        if decision.finished and None in paired:
            raise UnprovenHistory(f"Missing terminal action: {key}")
        turns.append(replace(decision, actions=paired, deliveries=tuple(proofs[key].values())))
    return History(current, tuple(turns))
