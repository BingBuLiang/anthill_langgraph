"""Immutable byte sets. Business references remain on their original spans."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby


@dataclass(frozen=True, order=True)
class Source:
    case_id: str
    observation_id: str
    blob_digest: str
    stream: str


@dataclass(frozen=True, order=True)
class Span:
    source: Source
    start: int
    end: int

    def __post_init__(self):
        if not 0 <= self.start < self.end:
            raise ValueError("Invalid material range")

    def verified_text(self, data: bytes) -> str:
        """Block split characters. Caller supplies the exact authorized archive slice."""
        if len(data) != self.end - self.start:
            raise ValueError("Incomplete material range")
        return data.decode("utf-8")


def segments(tagged):
    """Sweep endpoint changes per source, retaining every distinct covering label."""
    changes = defaultdict(lambda: defaultdict(int))
    for span, label in tagged:
        changes[span.source, span.start][label] += 1
        changes[span.source, span.end][label] -= 1
    for source, points in groupby(sorted(changes), key=lambda key: key[0]):
        active = {}
        start = 0
        for key in points:
            end = key[1]
            delta = changes[key]
            if not any(delta.values()):
                continue
            if active:
                yield Span(source, start, end), frozenset(active)
            for label, count in delta.items():
                active[label] = active.get(label, 0) + count
                if not active[label]:
                    del active[label]
            start = end


@dataclass(frozen=True, init=False)
class Ranges:
    spans: tuple[Span, ...]

    def __init__(self, spans=()):
        merged = []
        for s in sorted(spans):
            if merged and merged[-1].source == s.source and merged[-1].end >= s.start:
                last = merged[-1]
                merged[-1] = Span(s.source, last.start, max(last.end, s.end))
            else:
                merged.append(s)
        object.__setattr__(self, "spans", tuple(merged))

    def __bool__(self):
        return bool(self.spans)

    def __or__(self, other):
        return Ranges(self.spans + other.spans)

    def _parts(self, other):
        return segments((s, i) for i, group in enumerate((self, other)) for s in group.spans)

    def __and__(self, other):
        return Ranges(s for s, labels in self._parts(other) if len(labels) == 2)

    def __sub__(self, other):
        return Ranges(s for s, labels in self._parts(other) if labels == {0})

    def covers(self, required):
        return not (required - self)
