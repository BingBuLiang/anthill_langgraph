"""Offline acceptance against the archived December 8 case."""

import unittest
from collections import Counter
from pathlib import Path

from anthill.trace_replay.analysis import analyze
from anthill.trace_replay.renderer import render
from anthill.trace_replay.replay import build

ROOT = Path(__file__).resolve().parents[2] / ".anthill/ctbench/20261208-232458-Q1"


@unittest.skipUnless(ROOT.is_dir(), "Q1 archive unavailable")
class ReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = build(ROOT)["events"]
        cls.stats = analyze(cls.events)

    def state(self, step):
        return {c["key"]: c for e in self.events[:step] for c in e["changes"]}

    def test_wire(self):
        self.assertEqual(len(self.events), 657)
        self.assertEqual(sum("request" in e for e in self.events), 29)
        self.assertEqual(sum("response" in e for e in self.events), 27)
        self.assertEqual(sum("tool" in e for e in self.events), 48)
        self.assertEqual(self.stats["agents"]["HVA"]["missing"], [405, 532])
        self.assertEqual(
            sum(a["tokens"]["total_tokens"] for a in self.stats["agents"].values()), 651357
        )

    def test_versions(self):
        self.assertFalse(self.state(15))
        before = self.state(16)
        self.assertEqual(
            Counter(c["group"] for c in before.values()), dict(node=12, edge=6, obs=1, ev=1)
        )
        (key,) = [
            k
            for k, c in before.items()
            if c["group"] == "node" and c["value"]["object"]["identity"].get("name") == "Vlanif120"
        ]
        self.assertNotIn("configured_ip_prefixes", self.state(39)[key]["value"]["attributes"])
        self.assertIn("configured_ip_prefixes", self.state(40)[key]["value"]["attributes"])
        self.assertNotIn("physical_state", self.state(40)[key]["value"]["attributes"])
        self.assertIn("physical_state", self.state(52)[key]["value"]["attributes"])
        self.assertEqual(before, self.state(16))

    def test_rejection_reuse_and_read(self):
        self.assertEqual(self.events[369]["failure"], "BATCH_REJECTED")
        self.assertEqual(self.events[500]["result"], "REUSED")
        self.assertEqual(self.state(367), self.state(370))
        self.assertEqual(self.state(500), self.state(504))
        self.assertEqual(sum(c["group"] == "ev" for c in self.events[504]["changes"]), 1)
        self.assertEqual(
            [e["step"] for e in self.events if "read" in e], [16, 22, 40, 46, 52, 58, 178, 505]
        )

    def test_cognition(self):
        final = self.state(657)
        graph = self.events[-1]["raw"]["payload"]["cognition_graph"]
        self.assertEqual(
            Counter(c["group"] for c in final.values()),
            dict(node=134, edge=138, ev=8, obs=8, hyp=1, claim=5, eval=5, rel=4, span=14),
        )
        self.assertCountEqual(
            [c["value"] for c in final.values() if c["group"] == "rel"], graph["relations"]
        )
        basis = {
            b["ref"] for c in final.values() if c["group"] == "eval" for b in c["value"]["basis"]
        }
        basis.update(c["value"]["source"]["ref"] for c in final.values() if c["group"] == "rel")
        self.assertEqual(basis, {a["ref"] for a in graph["nodes"] if a["kind"] == "evidence"})
        (h,) = [a for a in graph["nodes"] if a["kind"] == "hypothesis"]
        self.assertNotIn(h["ref"], self.state(210))
        self.assertIsNone(self.state(622)[h["ref"]]["value"]["evidence_assessment"])
        self.assertEqual(self.state(623)[h["ref"]]["value"]["evidence_assessment"], h["status"])
        self.assertEqual(self.state(211)[h["ref"]]["value"]["mechanism"], h["mechanism"])
        self.assertEqual((h["version"], h["snapshot_version"]), (1, 2))

    def test_collaboration(self):
        self.assertEqual(
            self.stats["messages"], dict(REQUEST=[302], REPORT=[589], HANDOFF=[], INFORM=[])
        )
        self.assertEqual(
            self.events[587]["raw"]["payload"]["report_ref"],
            self.events[619]["raw"]["payload"]["report_ref"],
        )
        self.assertEqual([e["step"] for e in self.events if e.get("submission")], [656])
        self.assertEqual([e["step"] for e in self.events if e.get("final")], [657])

    def test_embedded_html(self):
        html = render(ROOT)
        self.assertNotIn("<script src=", html)
        self.assertEqual(html.count("</script>"), 2)
        self.assertNotIn("{{data}}", html)


class RuntimeReplayTest(unittest.TestCase):
    def replay(self, run):
        import json

        from anthill.trace_replay.runtime import build_runtime

        directory = ROOT.parent / run
        if not directory.exists():
            self.skipTest("local CTBench archive unavailable")
        result = json.loads((directory / f"{run}.json").read_bytes())
        data = build_runtime(directory / "state.sqlite3", result["case_id"], sdk_root=directory)
        events = data["events"]
        self.assertEqual([e["raw"] for e in events], result["diagnosis_trace"])
        self.assertEqual(data["notes"], [])
        return events

    def test_current_complete(self):
        events = self.replay("20261215-031458-Q1")
        stats = analyze(events)
        self.assertEqual(
            stats["messages"], dict(HANDOFF=[76], REQUEST=[147, 427], REPORT=[396, 435], INFORM=[])
        )
        self.assertEqual(events[400]["receipts"], [396])
        self.assertEqual(events[140]["submission"], "REJECTED")
        self.assertEqual(events[443]["submission"], "EXECUTED")
        self.assertEqual([e["step"] for e in events if "final" in e], [455])
        self.assertEqual(events[454]["decision"], "complete")
        self.assertEqual(sum(len(a["calls"]) for a in stats["agents"].values()), 56)
        self.assertEqual(
            stats["evolution"][-1][1],
            dict(node=5, edge=5, obs=9, ev=9, span=14, hyp=1, claim=4, rel=15),
        )

    def test_current_stopped_with_saved_candidate(self):
        events = self.replay("20261215-124722-Q37")
        self.assertTrue(any(e["kind"] == "result_proposed" for e in events))
        self.assertFalse(any("final" in e for e in events))
        self.assertEqual(events[-1]["result"], "BUDGET_EXHAUSTED")
        self.assertEqual(sum(e.get("physical", 0) for e in events), 66)


class RequestArchiveTest(unittest.TestCase):
    def test_missing_or_mismatched_request_is_never_projected(self):
        from anthill.trace_replay.parser import attach_request

        for sample in (
            None,
            {"body_sha256": "other", "body": {"messages": []}},
            {"body_sha256": "wire", "body_status": "omitted_secret"},
        ):
            event = {}
            attach_request(event, sample, "wire")
            self.assertNotIn("request", event)
            self.assertIn("request_gap", event)

    def test_recorded_body_is_not_claimed_as_original_wire(self):
        from anthill.trace_replay.parser import attach_request

        event = {}
        body = {"messages": [{"role": "system", "content": "<redacted>"}]}
        attach_request(event, {"body_sha256": "wire", "body": body}, "wire")
        self.assertEqual(event["request"], body)
        self.assertFalse(event["audit"]["compact_matches_wire"])

    def test_sdk_request_and_provider_usage_match_original_records(self):
        import json

        from anthill.trace_replay.runtime import build_runtime

        directory = ROOT.parent / "20261215-031458-Q1"
        if not directory.exists():
            self.skipTest("local CTBench archive unavailable")
        case_id = json.loads((directory / f"{directory.name}.json").read_bytes())["case_id"]
        db = directory / "state.sqlite3"
        events = build_runtime(db, case_id, sdk_root=directory)["events"]
        requests = [e for e in events if e["kind"] == "provider_request"]
        responses = [e for e in events if e["kind"] == "provider_response"]
        for i, (req, res) in enumerate(zip(requests, responses, strict=True), 1):
            sdk = directory / "sdk"
            sent = json.loads((sdk / f"{i:04}-request.json").read_bytes())
            received = json.loads((sdk / f"{i:04}-response.json").read_bytes())
            self.assertEqual(req["request"], sent["body"])
            self.assertEqual(req["audit"]["body_sha256"], req["raw"]["payload"]["wire_sha256"])
            self.assertEqual(res["usage"], received["body"]["usage"])
            self.assertNotIn("usage", req)
        no_sdk = build_runtime(db, case_id)
        self.assertFalse(any("request" in event for event in no_sdk["events"]))
        self.assertTrue(no_sdk["notes"])
