"""Shared source cache, task-specific advice, explicit delivery acknowledgement."""

import asyncio
from collections import OrderedDict
from threading import RLock

from .admission import ReviewedMethod, admit
from .models import Advice, Snapshot
from .retrieval import SourceIndex
from .trigger import Trigger


class PaperKnowledge:
    def __init__(
        self,
        index: SourceIndex,
        reviewed: tuple[ReviewedMethod, ...] = (),
        *,
        threshold: int = 2,
        cache_limit: int = 128,
    ):
        self.index = index
        self.reviewed = tuple(reviewed)
        self.trigger = Trigger(threshold)
        self.cache_limit = max(1, cache_limit)
        self._source = OrderedDict()
        self._bound: dict[tuple, tuple[Snapshot, Advice]] = {}
        self._latest: dict[tuple, Snapshot] = {}
        self._deferred: dict[tuple, tuple[Snapshot, tuple]] = {}
        self._delivered: set[tuple] = set()
        self._lock = RLock()
        self._pending: dict[str, asyncio.Task] = {}
        self._closed = False

    @staticmethod
    def _query_key(query: str) -> str:
        return " ".join(query.casefold().split())

    @classmethod
    def _material_key(cls, snapshot: Snapshot) -> tuple:
        """Opaque revision is not meaningful evidence; compare stable facts."""
        return (
            snapshot.scope,
            cls._query_key(snapshot.query),
            snapshot.object_id,
            frozenset(snapshot.observations),
            frozenset(snapshot.hypotheses),
            frozenset(snapshot.authorized_checks),
            frozenset(snapshot.completed_checks),
            frozenset(snapshot.uncovered),
            snapshot.conflicting,
            snapshot.validation_pending,
            snapshot.closing,
        )

    def schedule_prefetch(self, query: str) -> bool:
        """At most two distinct background reads; never wait for a retrieval."""
        key = self._query_key(query)
        if not key or self._closed:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if key in self._pending or len(self._pending) >= 2:
            return False
        with self._lock:
            if (self.index.version, key) in self._source:
                return False
        task = loop.create_task(asyncio.to_thread(self.prefetch, key))
        self._pending[key] = task

        def settled(done):
            if self._pending.get(key) is done:
                self._pending.pop(key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(settled)
        return True

    async def close(self) -> None:
        """Cancel scheduling and release task-specific state at native shutdown."""
        with self._lock:
            self._closed = True
            tasks = tuple(self._pending.values())
            self._pending.clear()
            self._source.clear()
            for scope in tuple(self._latest):
                self.expire(scope)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def prefetch(self, query: str):
        # Cache immutable candidates only. Never hold the role-state lock over
        # I/O: a pending prefetch cannot lock out an unrelated dispatch.
        if not self.index.valid():
            with self._lock:
                self._source.clear()
            return ()
        query = self._query_key(query)
        key = (self.index.version, query)
        with self._lock:
            if self._closed:
                return ()
            if key in self._source:
                self._source.move_to_end(key)
                return self._source[key]
        hits = self.index.search(query)
        if not self.index.valid():
            return ()
        with self._lock:
            if self._closed:
                return ()
            self._source[key] = hits
            self._source.move_to_end(key)
            if len(self._source) > self.cache_limit:
                self._source.popitem(last=False)
        return hits

    def advise(self, snapshot: Snapshot) -> Advice | None:
        if not self.index.valid():
            return None
        with self._lock:
            if snapshot.closing:
                self.expire(snapshot.scope)
                return None
            if self._closed or not snapshot.valid():
                return None
            self._latest[snapshot.scope] = snapshot
            existing = self._bound.get(snapshot.scope)
            if existing and existing[0] == snapshot and self.current(snapshot, existing[1]):
                return existing[1]
            self._bound.pop(snapshot.scope, None)
            gaps = self.trigger.evaluate(snapshot)
            deferred = self._deferred.get(snapshot.scope)
            if (
                not gaps
                and deferred
                and self._material_key(deferred[0]) == self._material_key(snapshot)
            ):
                gaps = deferred[1]
            self._deferred.pop(snapshot.scope, None)
            if not gaps:
                return None
            pending_key = self._query_key(snapshot.query)
            if (
                pending_key in self._pending
                and (self.index.version, pending_key) not in self._source
            ):
                self._deferred[snapshot.scope] = (snapshot, gaps)
                return None
        hits = self.prefetch(snapshot.query)
        source_set = frozenset(hit.source for hit in hits)
        ranks = {
            source: min(hit.rank for hit in hits if hit.source == source) for source in source_set
        }
        candidates = []
        for method in self.reviewed:
            evaluation = admit(method, snapshot, gaps, source_set)
            if evaluation:
                score, advice = evaluation
                candidates.append(
                    (score / method.cost, -ranks[advice.source], advice.method_id, advice)
                )
        with self._lock:
            # A concurrent assignment update invalidates these results. Only
            # unbound source hits survive into a different revision.
            if self._latest.get(snapshot.scope) != snapshot or not self.index.valid():
                return None
            candidates = [item for item in candidates if item[3].key not in self._delivered]
            if not candidates:
                return None
            advice = sorted(candidates, key=lambda item: (-item[0], -item[1], item[2]))[0][3]
            self._bound[snapshot.scope] = (snapshot, advice)
            return advice

    def current(self, snapshot: Snapshot, advice: Advice) -> bool:
        with self._lock:
            return bool(
                snapshot.valid()
                and not snapshot.closing
                and snapshot.validation_pending
                and self._latest.get(snapshot.scope) == snapshot
                and advice.scope == snapshot.scope
                and advice.revision == snapshot.revision
                and advice.check in snapshot.authorized_checks
                and advice.check not in snapshot.completed_checks
                and self._bound.get(snapshot.scope) == (snapshot, advice)
                and advice.key not in self._delivered
                and self.index.valid()
            )

    def delivered(self, snapshot: Snapshot, advice: Advice) -> bool:
        """Call only after native confirmed dispatch, never on fit or preparation."""
        with self._lock:
            if not self.current(snapshot, advice):
                return False
            self._delivered.add(advice.key)
            self._bound.pop(snapshot.scope, None)
            return True

    def expire(self, scope: tuple) -> None:
        with self._lock:
            self._bound.pop(scope, None)
            self._latest.pop(scope, None)
            self._deferred.pop(scope, None)
            self.trigger.expire(scope)
            self._delivered = {key for key in self._delivered if key[0] != scope}

    def prune(self, active_scopes: set[tuple], *, case_id: str | None = None) -> None:
        """Retire scopes only for a named case or cases represented by active scopes."""
        cases = {case_id} if case_id is not None else {scope[0] for scope in active_scopes}
        with self._lock:
            for scope in tuple(self._latest):
                if scope[0] in cases and scope not in active_scopes:
                    self.expire(scope)

    def expire_case(self, case_id: str) -> None:
        """Release all task-specific material after the native case closes."""
        with self._lock:
            for scope in tuple(self._latest):
                if scope[0] == case_id:
                    self.expire(scope)


def build_from_env(reviewed: tuple[ReviewedMethod, ...] = ()) -> PaperKnowledge | None:
    """Opt-in only; the reviewer registry must be supplied by trusted code."""
    import os

    if os.environ.get("ANTHILL_PAPER_KNOWLEDGE_ENABLED") != "1":
        return None
    idx = SourceIndex(
        os.environ.get("ANTHILL_PAPER_FULLTEXT"),
        os.environ.get("ANTHILL_PAPER_CARDS"),
        os.environ.get("ANTHILL_PAPER_FULLTEXT_SHA256", ""),
        os.environ.get("ANTHILL_PAPER_CARDS_SHA256", ""),
    )
    return PaperKnowledge(idx, reviewed) if idx.valid() else None
