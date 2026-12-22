"""Synthetic unit tests for the optional paper knowledge producer."""

import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from anthill.paper_knowledge import (
    Check,
    Gap,
    Hypothesis,
    Observation,
    Outcome,
    PaperKnowledge,
    ReviewedMethod,
    Role,
    Snapshot,
    Source,
    SourceIndex,
    Trigger,
    Truth,
)


def digest(data: bytes):
    return sha256(data).hexdigest()


class ProducerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = Path(self.tmp.name) / "paper.sqlite3"
        text = "Configuration reference declaration validation"
        self.source = Source("paper", 1, digest(text.encode()), 1, 1)
        with closing(sqlite3.connect(p)) as db, db:
            db.executescript("""
                CREATE TABLE passages(id INTEGER PRIMARY KEY,document_id TEXT,page INTEGER,
                                      block INTEGER,text_sha256 TEXT,text TEXT);
                CREATE VIRTUAL TABLE chapters USING fts5(text,content='passages',content_rowid='id');
            """)
            db.execute(
                "INSERT INTO passages VALUES(?,?,?,?,?,?)",
                (1, "paper", 1, 1, self.source.digest, text),
            )
            db.execute("INSERT INTO chapters(chapters) VALUES('rebuild')")
        self.check = Check("obj", "read", "exact")
        self.idx = SourceIndex(p, None, digest(p.read_bytes()), "")
        self.method = ReviewedMethod(
            "reviewed",
            self.source,
            frozenset(Role),
            frozenset({"reference"}),
            "read",
            "decl",
            (("decl", frozenset({Outcome.SUPPORT})), ("not:decl", frozenset({Outcome.REFUTE}))),
            "observed declaration",
            "observed matching counterexample",
            "unavailable is unknown",
            lambda _: self.check,
        )
        self.service = PaperKnowledge(self.idx, (self.method,))
        self.snapshot = Snapshot(
            "case",
            Role.GDA,
            "rev1",
            "configuration reference",
            object_id="obj",
            observations=(Observation("obj", "f1", "reference"),),
            authorized_checks=(self.check,),
        )

    def test_opt_in_coverage_and_dedup(self):
        advice = self.service.advise(self.snapshot)
        self.assertIsNotNone(advice)
        self.assertEqual(advice.gap, Gap.CHALLENGE)
        self.assertEqual(advice.authority, "advisory_only")
        self.assertTrue(self.service.current(self.snapshot, advice))
        self.assertEqual(self.service.advise(self.snapshot), advice)
        # Preparation alone does not consume. Actual dispatch does.
        self.assertTrue(self.service.delivered(self.snapshot, advice))
        self.assertIsNone(self.service.advise(self.snapshot))

    def test_unavailable_scope_and_stale(self):
        advice = self.service.advise(self.snapshot)
        self.assertFalse(self.service.current(replace(self.snapshot, revision="new"), advice))
        self.assertFalse(self.service.current(replace(self.snapshot, authorized_checks=()), advice))
        self.assertFalse(self.service.current(replace(self.snapshot, case_id="other"), advice))
        self.assertIsNone(
            self.service.advise(
                replace(self.snapshot, revision="new", completed_checks=(self.check,))
            )
        )
        self.assertIsNone(
            PaperKnowledge(self.idx, (self.method,)).advise(
                replace(self.snapshot, authorized_checks=())
            )
        )
        self.assertIsNone(
            PaperKnowledge(self.idx, (self.method,)).advise(replace(self.snapshot, observations=()))
        )

    def test_hva_scope_distinct(self):
        h = Hypothesis("h", Truth.ACTIVE, mechanism="decl")
        a = replace(self.snapshot, role=Role.HVA, assignment="a", subject="h", hypotheses=(h,))
        b = replace(a, assignment="b")
        aa, bb = self.service.advise(a), self.service.advise(b)
        self.assertIsNotNone(aa)
        self.assertIsNotNone(bb)
        self.assertFalse(self.service.current(b, aa))
        self.assertTrue(self.service.delivered(a, aa))
        self.assertTrue(self.service.current(b, bb))

    def test_mismatched_source_and_unknown(self):
        bad = replace(self.method, source=replace(self.source, digest="wrong"))
        self.assertIsNone(PaperKnowledge(self.idx, (bad,)).advise(self.snapshot))
        unknown = replace(
            self.method,
            outcomes=(
                ("decl", frozenset({Outcome.UNKNOWN})),
                ("not:decl", frozenset({Outcome.REFUTE})),
            ),
        )
        self.assertIsNone(PaperKnowledge(self.idx, (unknown,)).advise(self.snapshot))
        both = replace(
            self.method,
            outcomes=(
                ("decl", frozenset({Outcome.BOTH})),
                ("not:decl", frozenset({Outcome.REFUTE})),
            ),
        )
        self.assertIsNone(PaperKnowledge(self.idx, (both,)).advise(self.snapshot))

    def test_one_sided_exploration_only(self):
        method = replace(
            self.method,
            exploration_only=True,
            outcomes=(
                ("decl", frozenset({Outcome.SUPPORT})),
                ("not:decl", frozenset({Outcome.UNKNOWN})),
            ),
        )
        service = PaperKnowledge(self.idx, (method,))
        advice = service.advise(self.snapshot)
        self.assertEqual(advice.gap, Gap.EXPLORATION)
        self.assertIn("unknown-only", advice.text)
        self.assertIn("UNKNOWN", advice.text)
        self.assertNotIn("observed matching counterexample", advice.text)
        h = Hypothesis("h", Truth.ACTIVE, mechanism="decl")
        self.assertIsNone(
            service.advise(
                replace(self.snapshot, role=Role.HVA, assignment="a", subject="h", hypotheses=(h,))
            )
        )

    def test_hva_supportive_only_exact_assignment(self):
        method = replace(
            self.method,
            exploration_only=True,
            supportive_only=True,
            outcomes=(
                ("decl", frozenset({Outcome.SUPPORT})),
                ("not:decl", frozenset({Outcome.UNKNOWN})),
            ),
        )
        h = Hypothesis("h", Truth.ACTIVE, mechanism="decl")
        state = replace(self.snapshot, role=Role.HVA, assignment="a", subject="h", hypotheses=(h,))
        advice = PaperKnowledge(self.idx, (method,)).advise(state)
        self.assertIsNotNone(advice)
        self.assertEqual(advice.gap, Gap.VALIDATION)
        self.assertIn("Supportive-only", advice.text)
        self.assertIn("UNKNOWN", advice.text)
        self.assertNotIn("observed matching counterexample", advice.text)
        self.assertIsNone(
            PaperKnowledge(self.idx, (method,)).advise(replace(state, subject="other"))
        )
        self.assertIsNone(
            PaperKnowledge(self.idx, (method,)).advise(
                replace(state, hypotheses=(replace(h, mechanism=""),))
            )
        )
        self.assertIsNone(
            PaperKnowledge(self.idx, (method,)).advise(replace(state, authorized_checks=()))
        )
        self.assertIsNone(
            PaperKnowledge(self.idx, (method,)).advise(replace(state, observations=()))
        )
        bad = replace(
            method,
            outcomes=(
                ("decl", frozenset({Outcome.SUPPORT})),
                ("not:decl", frozenset({Outcome.REFUTE})),
            ),
        )
        self.assertIsNone(PaperKnowledge(self.idx, (bad,)).advise(state))

    def test_no_repeat_and_no_false_stall(self):
        trigger = Trigger(2)
        state = replace(self.snapshot, object_id="", uncovered=("new",))
        self.assertNotIn(Gap.COVERAGE, trigger.evaluate(state))
        self.assertNotIn(Gap.COVERAGE, trigger.evaluate(state))
        self.assertIn(Gap.COVERAGE, trigger.evaluate(replace(state, revision="rev2")))

    def test_revisit_only_with_new_evidence(self):
        advice = self.service.advise(self.snapshot)
        self.assertTrue(self.service.delivered(self.snapshot, advice))
        self.assertIsNone(self.service.advise(replace(self.snapshot, revision="later")))
        changed = replace(
            self.snapshot, revision="fresh", observations=(Observation("obj", "f2", "reference"),)
        )
        second = self.service.advise(changed)
        self.assertIsNotNone(second)
        self.assertNotEqual(advice.key, second.key)

    def test_unchanged_discrimination_does_not_retrigger(self):
        hypotheses = (
            Hypothesis("h1", Truth.ACTIVE, mechanism="a"),
            Hypothesis("h2", Truth.ACTIVE, mechanism="b"),
        )
        state = replace(self.snapshot, hypotheses=hypotheses)
        trigger = Trigger()
        self.assertIn(Gap.DISCRIMINATION, trigger.evaluate(state))
        self.assertNotIn(Gap.DISCRIMINATION, trigger.evaluate(replace(state, revision="rt")))
        self.assertNotIn(Gap.DISCRIMINATION, trigger.evaluate(replace(state, revision="rt2")))

    def test_async_prefetch_and_shutdown(self):
        async def case():
            self.assertTrue(self.service.schedule_prefetch("configuration reference"))
            self.assertFalse(self.service.schedule_prefetch("Configuration  Reference"))
            self.assertTrue(self.service.schedule_prefetch("declaration"))
            self.assertFalse(self.service.schedule_prefetch("validation"))
            await self.service.close()
            self.assertFalse(self.service.schedule_prefetch("other"))
            self.assertIsNone(self.service.advise(self.snapshot))

        asyncio.run(case())

    def test_grouped_lexical_query(self):
        self.assertEqual(
            self.idx.search("configuration reference|other && declaration|unseen")[0].source,
            self.source,
        )
        self.assertEqual(self.idx.search("configuration reference && unmatched"), ())
        self.assertEqual(self.idx.search("configuration| && declaration"), ())

    def test_pending_prefetch_rebinds_latest_meaningful_state(self):
        async def case():
            self.assertTrue(self.service.schedule_prefetch(self.snapshot.query))
            self.assertIsNone(self.service.advise(self.snapshot))
            await asyncio.gather(*tuple(self.service._pending.values()))
            later = replace(
                self.snapshot, revision="next-decision", query="CONFIGURATION   REFERENCE"
            )
            advice = self.service.advise(later)
            self.assertIsNotNone(advice)
            self.assertEqual(advice.revision, later.revision)
            self.assertFalse(self.service.current(self.snapshot, advice))
            self.assertTrue(self.service.current(later, advice))
            await self.service.close()

        asyncio.run(case())

    def test_pending_prefetch_does_not_rebind_different_query(self):
        async def case():
            self.assertTrue(self.service.schedule_prefetch(self.snapshot.query))
            self.assertIsNone(self.service.advise(self.snapshot))
            await asyncio.gather(*tuple(self.service._pending.values()))
            later = replace(self.snapshot, revision="later", query="different query")
            self.assertIsNone(self.service.advise(later))
            await self.service.close()

        asyncio.run(case())

    def test_prune_only_target_case(self):
        a = self.service.advise(self.snapshot)
        other = replace(self.snapshot, case_id="another")
        b = self.service.advise(other)
        self.service.prune(set(), case_id=self.snapshot.case_id)
        self.assertFalse(self.service.current(self.snapshot, a))
        self.assertTrue(self.service.current(other, b))

    def test_bad_index(self):
        bad = SourceIndex(self.idx.fulltext, None, "0" * 64, "")
        self.assertEqual(bad.search("reference"), ())
        self.assertIsNone(PaperKnowledge(bad, (self.method,)).advise(self.snapshot))


if __name__ == "__main__":
    unittest.main()
