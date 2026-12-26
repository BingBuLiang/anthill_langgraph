"""Select disjoint interaction (H) and investigation (M) windows over one history."""

import re
from collections import deque
from dataclasses import dataclass

from anthill.context.decision_history import History, Task, Turn, UnprovenHistory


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
    occurrences: tuple[str]  # A record always belongs to exactly one turn.
    ordinal: int

    @property
    def key(self):
        return self.occurrences[0], self.ordinal


@dataclass(frozen=True)
class Selection:
    units: int
    h: tuple[str, ...]
    protected: tuple[str, ...]
    m: tuple[Group, ...]
    current: tuple[Group, ...]
    prior: tuple[Group, ...]
    latest: Group | None


_TAG = re.compile(r"<(/?)(assessment|gap|plan)>", re.IGNORECASE)


def memory_records(turn: Turn):
    """Recover intact spans locally; only whitespace can separate a paired A and G."""
    text = turn.message.get("content") or ""
    opened = pending = None
    ordinal = 0
    for tag in _TAG.finditer(text):
        if not tag[1]:
            opened = tag
            continue
        start, opened = opened, None
        name = tag[2].lower()
        if (not start or start[2].lower() != name or name == "plan"
                or not text[start.end():tag.start()].strip()):
            continue
        raw = text[start.start():tag.end()]
        if pending:
            assessment, end = pending
            pending = None
            paired = name == "gap" and not text[end:start.start()].strip()
            yield Group(turn.task, assessment, raw if paired else None, (turn.turn,), ordinal)
            ordinal += 1
            if paired:
                continue
        if name == "assessment":
            pending = raw, tag.end()
        else:
            yield Group(turn.task, None, raw, (turn.turn,), ordinal)
            ordinal += 1
    if pending:
        yield Group(turn.task, pending[0], None, (turn.turn,), ordinal)


def select(history: History, *, authorized, revisions, forced=(), h=5, m=10) -> Selection:
    """Completion counts toward H. Delivery protects turns independently of their age."""
    if type(h) is not int or type(m) is not int or min(h, m) < 1:
        raise ValueError("H and M must be positive integers")
    task = history.current
    forced = set(forced)
    seen = set()
    window = deque(maxlen=h)
    protected = []
    units = 0
    for turn in history.turns:
        key = turn.turn
        if turn.task.scope != task.scope or key in seen:
            raise UnprovenHistory(f"Wrong owner or duplicate decision: {key}")
        seen.add(key)
        if key in forced or not turn.ready:
            protected.append(key)
        if turn.task == task and turn.finished:
            units += 1
            window.append(key)
    if forced - seen:
        raise UnprovenHistory("Unknown protected turn")

    excluded = set(window).union(protected)
    eligible = deque(maxlen=m)
    for turn in history.turns:
        if turn.turn in excluded or turn.turn not in authorized:
            continue
        source = turn.task
        if source != task and not (
            task.hypothesis_id and task.request and source.request
            and source.hypothesis_id == task.hypothesis_id and source.task_id == task.task_id
        ):
            continue
        eligible.extend(memory_records(turn))
    current = tuple(g for g in eligible if g.task == task)
    prior = tuple(g for g in eligible if g.task != task)
    return Selection(units, tuple(window), tuple(protected), tuple(eligible),
                     current, prior, current[-1] if current else None)
