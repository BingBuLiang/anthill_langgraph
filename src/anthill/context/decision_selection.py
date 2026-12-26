"""Independent interaction (H) and investigation (M) windows over one history."""

import re
from collections import deque
from dataclasses import dataclass
from json import dumps

from anthill.context.decision_history import History, Task, Turn, UnprovenHistory
from anthill.contracts.base import strict_json


@dataclass(frozen=True)
class Body:
    assessment: str | None = None
    gap: str | None = None
    plan: str | None = None


_OPEN = re.compile(r"<(assessment|gap|plan)>")
_MARKUP = re.compile(r"<(?:/?[^\W\d]|[!?]|\s*/?\s*(?:assessment|gap|plan)\b)")


def classify(content: str | None) -> Body | None:
    """None means ambiguous (never fold). Plain or empty text has no fields."""
    if content is not None and not isinstance(content, str):
        return None
    if not content or not _MARKUP.search(content):
        return Body()
    fields = {}
    text = content.strip()
    while text:
        tag = _OPEN.match(text)
        if not tag or (name := tag[1]) in fields:
            return None
        value, close, rest = text[tag.end():].partition(f"</{name}>")
        if not close or not value.strip() or _MARKUP.search(value):
            return None
        fields[name] = value
        text = rest.lstrip()
    return Body(**fields)


@dataclass(frozen=True)
class Group:
    task: Task
    assessment: str | None
    gap: str | None
    occurrences: tuple[str, ...]  # The first occurrence fixes age and provenance.


@dataclass(frozen=True)
class Selection:
    units: int
    h: tuple[str, ...]
    protected: tuple[str, ...]
    m: tuple[Group, ...]
    current: tuple[Group, ...]
    prior: tuple[Group, ...]
    latest: Group | None


def _read_key(turn: Turn, body: Body | None, revision):
    """Revision covers source versions and permissions at the original decision."""
    if (body is None or not revision or not turn.execution or not turn.actions
            or any(d.material != "unchanged" for d in turn.deliveries)):
        return None
    batch = []
    for call, action in zip(turn.message["tool_calls"], turn.actions, strict=True):
        if not action or action["name"] != "read_observation":
            return None
        try:
            args = strict_json(call["function"]["arguments"])
        except (ValueError, RecursionError):
            return None
        if not isinstance(args, dict):
            return None
        if "feedback" in action:
            oid, ranges = args.get("observation_id"), args.get("line_range")
            if not isinstance(oid, str) or not oid or not isinstance(ranges, list) or not ranges:
                return None
            if len(ranges) == 2 and all(type(n) is int for n in ranges):
                ranges = [ranges]
            if any(not isinstance(r, list) or len(r) != 2
                   or any(type(n) is not int for n in r) or not 1 <= r[0] <= r[1]
                   for r in ranges):
                return None
            feedback = action.get("feedback")
            if (action["outcome"] != "EXECUTED" or not isinstance(feedback, dict)
                    or feedback.get("status") != "SUCCEEDED"
                    or feedback.get("observation_id") != oid
                    or not isinstance(feedback.get("segments"), list)
                    or not feedback["segments"]):
                return None
        else:
            if (not args.get("observation") or not isinstance(args.get("purpose"), str)
                    or not args["purpose"].strip()):
                return None
            if action["outcome"] in {"FAILED", "REJECTED"}:
                if not action.get("reason_code"):
                    return None
            else:
                result = action.get("result")
                if (action["outcome"] != "EXECUTED" or not isinstance(result, dict)
                        or not result.get("status")):
                    return None
                if result["status"] == "OK" and (
                    result.get("observation_id") != args["observation"] or not result.get("byte_range")
                ):
                    return None
        # Keep unknown fields; only discard checked identities and journal coordinates.
        native = {k: v for k, v in call.items() if k != "id"}
        native["function"] = {**call["function"], "arguments": args}
        result = {k: v for k, v in action.items()
                  if k not in {"turn", "ordinal", "actor", "kind", "call_id"}}
        batch.append((native, result))
    original = {k: v for k, v in turn.message.items() if k != "tool_calls"}
    return turn.execution, revision, dumps((original, batch), sort_keys=True)


def select(history: History, *, authorized, revisions, forced=(), h=5, m=15) -> Selection:
    """Select identities only for H/P, never permission to replay their contents.

    authorized identifies turns currently cleared for private recognition reuse.
    revisions maps turns to verified source/authority versions at decision time.
    Unknown comparability prevents folding, not ordinary interaction counting.
    """
    if type(h) is not int or type(m) is not int or min(h, m) < 1:
        raise ValueError("H and M must be positive integers")
    task = history.current
    forced = set(forced)
    parsed = {}
    window = deque(maxlen=h)
    protected = []
    units = 0
    blocked = False
    previous = None
    for turn in history.turns:
        key = turn.turn
        if turn.task.scope != task.scope or key in parsed:
            raise UnprovenHistory(f"Wrong owner or duplicate decision: {key}")
        body = parsed[key] = classify(turn.message.get("content"))
        if turn.boundary or turn.task != task:
            previous = None
        ready = turn.ready
        if turn.task == task and not ready:
            blocked = True
        if key in forced or not ready or (turn.task == task and blocked):
            protected.append(key)
        if turn.task != task or blocked:
            continue
        read = _read_key(turn, body, revisions.get(key))
        if read is not None and read == previous:
            window.pop()
        else:
            units += 1
        window.append(key)
        previous = read

    if forced - parsed.keys():
        raise UnprovenHistory("Unknown protected turn")

    groups: list[tuple[Task, tuple[str | None, str | None], list[str]]] = []
    last = None
    source = None
    for turn in history.turns:
        if turn.boundary or source != turn.task:
            last = None
        source = turn.task
        body = parsed[turn.turn]
        if body is None or not (body.assessment or body.gap):
            continue
        pair = body.assessment, body.gap
        if pair != last:
            groups.append((source, pair, []))
        groups[-1][2].append(turn.turn)
        last = pair

    eligible = deque(maxlen=m)
    for source, pair, occurrences in groups:
        if source != task and not (
            task.hypothesis_id and task.request and source.request
            and source.hypothesis_id == task.hypothesis_id and source.task_id == task.task_id
        ):
            continue
        if occurrences[0] in authorized:
            visible = tuple(t for t in occurrences if t in authorized)
            eligible.append(Group(source, pair[0], pair[1], visible))
    current = tuple(g for g in eligible if g.task == task)
    prior = tuple(g for g in eligible if g.task != task)
    return Selection(units, tuple(window), tuple(protected), tuple(eligible),
                     current, prior, current[-1] if current else None)
