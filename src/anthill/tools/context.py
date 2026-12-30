"""Restricted capability context passed to a tool instead of the Host instance."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from anthill.knowledge.skills import LoadedSkill
    from anthill.topology.pool import Query


class SkillProvider(Protocol):
    """The only skill capability a tool context exposes."""

    def get(self, skill_id: str) -> LoadedSkill | None: ...


class TopologyQueryProvider(Protocol):
    """Authorized, budgeted access to a topology selection."""

    def logical(self, request): ...

    def query(self, query: Query) -> dict: ...

    def update(self, action, feedback_factory) -> tuple[dict, dict]: ...


class LedgerProvider(Protocol):
    """Restricted diagnostic-ledger capability exposed to its business tool."""

    def update(self, request) -> dict: ...


class CliProvider(Protocol):
    def prepare(self, request) -> tuple: ...


class ObservationProvider(Protocol):
    def read(self, request): ...


class EvidenceProvider(Protocol):
    def record(self, request): ...
    def read(self, request): ...
    def search(self, request): ...


class SearchProvider(Protocol):
    def run(self, request): ...


class ObservationVisibility:
    """Queries the confirmed model input of the currently executing turn."""

    def __init__(self, tx, case_id, actor):
        self.tx, self.case_id, self.actor = tx, case_id, actor

    def _current(self):
        from anthill.context.working_set_facts import Indeterminate, read_attempts

        try:
            turn = self.tx.instances(self.case_id)[self.actor]["turn"]
            return next(a for a in read_attempts(self.tx, self.case_id, self.actor)
                        if a.turn == turn and a.completed)
        except (Indeterminate, StopIteration, KeyError, ValueError):
            return None

    def covers(self, oid, raw, bounds, stamp):
        from hashlib import sha256
        from json import dumps
        from anthill.context.material_ranges import Ranges, Source, Span
        from anthill.context.working_set_facts import (
            Indeterminate, current_material, delivered_actions, feedback_material,
        )

        source = Source(self.case_id, oid, raw.digest, raw.stream)
        required = Ranges(Span(source, start, end) for start, end in bounds)
        try:
            live = current_material(self.tx, self.case_id, self.actor)
            if not live.covers(required):
                return False
            revision = sha256(dumps(stamp).encode()).hexdigest()
            trusted = []
            for _, _, action in delivered_actions(self.tx, self.case_id, self.actor):
                facts = action.get("runtime_facts") or {}
                if action.get("name") == "search_observations":
                    valid = any(s.get("observation_id") == oid and s.get("stream") == raw.stream
                                and s.get("blob_digest") == raw.digest
                                and s.get("archive_revision") == revision
                                for s in facts.get("search_sources", ()))
                else:
                    valid = (facts.get("observation_id") == oid
                             and facts.get("stream") == raw.stream
                             and facts.get("_archive_digest") == raw.digest
                             and facts.get("_archive_stamp") == list(stamp))
                if valid:
                    trusted.extend(Span(source, item["start_byte"], item["end_byte"])
                                   for item, _ in feedback_material(action)
                                   if item.get("observation_id") == oid
                                   and item.get("_archive_digest") == raw.digest
                                   and item.get("stream") == raw.stream)
            return Ranges(trusted).covers(required)
        except (Indeterminate, KeyError, TypeError, ValueError):
            return False

    def evidence_search(self, key):
        from anthill.context.working_set_facts import Indeterminate, delivered_actions

        current = self._current()
        if current is None:
            return None
        try:
            confirmed = delivered_actions(self.tx, self.case_id, self.actor)
        except Indeterminate:
            return None
        for turn, ordinal, action in confirmed:
            if (action.get("name") == "search_evidence"
                    and action.get("outcome") == "EXECUTED"
                    and (action.get("runtime_facts") or {}).get("search_key") == key
                    and f"feedback:{turn}:{ordinal}" in current.included):
                return action["feedback"]
        return None

    def search(self, request, sources):
        from anthill.context.material_ranges import Ranges, Source, Span
        from anthill.context.working_set_facts import (
            Indeterminate, current_material, delivered_actions, feedback_material,
        )
        from anthill.contracts.base import strict_json

        current = self._current()
        if current is None:
            return None
        try:
            live = current_material(self.tx, self.case_id, self.actor)
            delivered = {(turn, ordinal) for turn, ordinal, _ in
                         delivered_actions(self.tx, self.case_id, self.actor)}
        except (Indeterminate, KeyError, TypeError, ValueError):
            return None
        identity = (list(request.observation_ids), request.query, request.regex,
                    request.ignore_case, request.page)
        for _, action in self.tx.actor_events(self.case_id, self.actor, kinds=("action",)):
            turn, ordinal = action.get("turn"), action.get("ordinal")
            if ((turn, ordinal) not in delivered
                    or f"feedback:{turn}:{ordinal}" not in current.included
                    or action.get("name") != "search_observations"
                    or action.get("outcome") != "EXECUTED"):
                continue
            feedback = action.get("feedback") or {}
            if (feedback.get("status") not in {"SUCCEEDED", "UNCHANGED"}
                    or action.get("runtime_facts", {}).get("search_sources") != sources
                    or not isinstance(feedback.get("matches"), list)):
                continue
            try:
                _, reply, _ = self.tx.turn(self.case_id, turn)
                call = reply["tool_calls"][ordinal]
                args = strict_json(call["function"]["arguments"])
                key = (args.get("observation_ids"), args.get("query"), args.get("regex", False),
                       args.get("ignore_case", False), args.get("page", 1))
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if key != identity:
                continue
            matches = feedback["matches"]
            if feedback["status"] == "UNCHANGED":
                # The preceding confirmed page may itself be a reuse receipt. Recheck
                # its original source versions above and its live bytes on every hop.
                ranges = action["runtime_facts"].get("reuse_ranges")
                if not isinstance(ranges, list) or bool(ranges) != bool(matches):
                    continue
            else:
                ranges = [row for row, _ in feedback_material(action)]
                if len(ranges) != len(matches):
                    continue
            required = Ranges(Span(Source(self.case_id, row["observation_id"],
                                          row["_archive_digest"], row["stream"]),
                                   row["start_byte"], row["end_byte"])
                              for row in ranges)
            if live.covers(required):
                return feedback, [{"observation_id": span.source.observation_id,
                                   "_archive_digest": span.source.blob_digest,
                                   "stream": span.source.stream,
                                   "start_byte": span.start, "end_byte": span.end}
                                  for span in required.spans]
        return None


@dataclass(frozen=True)
class ToolContext:
    case_id: str
    agent_id: str
    role: str
    skills: SkillProvider | None = None
    topology: TopologyQueryProvider | None = None
    ledger: LedgerProvider | None = None
    cli: CliProvider | None = None
    observation: ObservationProvider | None = None
    evidence: EvidenceProvider | None = None
    search: SearchProvider | None = None
