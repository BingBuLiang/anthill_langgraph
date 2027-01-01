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
    limit: int = 8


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


@dataclass(frozen=True)
class Run:
    first: Group
    last: Group
    covered: bool


def _normalize(text: str | None) -> str | None:
    if text is None:
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip() or None


def _equivalent(previous: Group, current: Group) -> bool:
    prev = (_normalize(previous.assessment), _normalize(previous.gap))
    curr = (_normalize(current.assessment), _normalize(current.gap))
    return curr != (None, None) and prev == curr


def memory_runs(history, authorized, native):
    """Coalesce equivalent adjacent records; a boundary survives tool-only turns."""
    task = history.current
    run = previous = None
    for turn in history.turns:
        source = turn.task
        allowed = turn.finished and turn.turn in authorized and (
            source == task or (
                task.hypothesis_id and task.request and source.request
                and source.hypothesis_id == task.hypothesis_id and source.task_id == task.task_id
                and source.scope == task.scope
            )
        )
        identity = source, turn.execution
        if run and (turn.boundary or not allowed or identity != previous):
            yield run
            run = None
        previous = identity
        if not allowed:
            continue
        for group in memory_records(turn):
            visible = turn.turn in native
            if run and _equivalent(run.last, group):
                run = Run(run.first, group, run.covered or visible)
            else:
                if run:
                    yield run
                run = Run(group, group, visible)
    if run:
        yield run


def select(history: History, *, authorized, revisions, forced=(), h=4, m=8) -> Selection:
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

    return _window(history, authorized, units, tuple(window), tuple(protected), m)


def after_fold(history, authorized, choice, native):
    """Keep frozen H and protection, even when a fold frees a memory source."""
    if not set(choice.h).difference(native):
        return choice
    return _window(history, authorized, choice.units, choice.h, choice.protected,
                   choice.limit, native)


def _window(history, authorized, units, window, protected, m, native=None):
    task = history.current
    if native is None:
        native = set(window).union(protected)
    eligible = deque((run.last for run in memory_runs(history, authorized, native)
                      if not run.covered), maxlen=m)
    current = tuple(g for g in eligible if g.task == task)
    prior = tuple(g for g in eligible if g.task != task)
    return Selection(units, tuple(window), tuple(protected), tuple(eligible),
                     current, prior, current[-1] if current else None, m)
