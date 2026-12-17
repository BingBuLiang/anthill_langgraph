"""Offline regressions for the opt-in CTBench trace file."""
import asyncio
from datetime import datetime
import json
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import run_ctbench_q1 as cli
import ctbench_trace as trace
from agents.models import ActionAnalysisReport, FaultSummary, ResultSummary, TroubleshootingStep
from ctbench_driver import ReplayResult


class TraceTests(unittest.TestCase):
    def test_real_cli_and_graph_with_stubbed_model(self):
        import graph
        resolver = SimpleNamespace(
            devices=["Lab_Node_A"],
            facts=lambda device: {"hostname": device, "reachable": True, "errors": []},
            resolve_result=lambda d, c: ReplayResult("1", d, d, c, c, "success", "sensitive stdout",
                                                     capture_found=True),
        )
        with tempfile.TemporaryDirectory(prefix="tr_") as tmp:
            path = Path(tmp)
            question = path / "q.json"
            question.write_text(json.dumps({"question":{"text":"(1) example IP mismatch."},
                "standard_answer":{"raw":"Lab_Node_A;Ethernet42;example IP mismatch"}}), encoding="utf-8")
            graph_inputs=[]
            for enabled in (False,True):
                plan=TroubleshootingStep(description="Read status", action_type="diagnostic",
                    commands=["display interface brief"], output_expectation="interface status", requires_approval=False)
                args=cli.parse_args(["--question-json",str(question),"--out",tmp]+(["--trace"] if enabled else []))
                loop=asyncio.new_event_loop()
                try:
                    with patch.object(socket.socket,"connect",side_effect=AssertionError("network forbidden")), \
                         patch("ctbench_driver.CTBenchResolver",return_value=resolver), \
                         patch.object(graph,"get_ctbench_resolver",return_value=resolver), \
                         patch.object(graph,"run_fault_summary",AsyncMock(return_value=SimpleNamespace(output=FaultSummary(hostname="Lab_Node_A")))), \
                         patch.object(graph,"run_action_planner",AsyncMock(return_value=SimpleNamespace(output=[plan]))), \
                         patch.object(graph,"run_action_analyzer",AsyncMock(return_value=SimpleNamespace(output=ActionAnalysisReport(
                             analysis="checked", findings=["example finding","password secret-value"], next_action_type="resolve",next_action_reason="fixture")))), \
                         patch.object(graph,"run_result_summary",AsyncMock(return_value=SimpleNamespace(output=ResultSummary(
                             resolution_status="Resolved",root_cause="Lab_Node_A;Ethernet42;example IP mismatch")))):
                        self.assertEqual(loop.run_until_complete(cli.run(args)),0)
                finally:
                    loop.close()
            runs=list(path.glob("ctbench_q1_run_*"))
            self.assertEqual(len(runs),2)
            scores=[json.loads((d/"CTBench_score_q1.json").read_text(encoding="utf-8"))["score"] for d in runs]
            self.assertEqual(scores[0],scores[1])
            target, = [d for d in runs if (d/"diagnosis_trace.json").exists()]
            raw=(target/"diagnosis_trace.json").read_text(encoding="utf-8")
            doc=json.loads(raw); events=doc["diagnosis_trace"]
            self.assertNotIn("sensitive stdout",raw)
            self.assertNotIn("secret-value",raw)
            self.assertEqual(doc["status"],"COMPLETED")
            self.assertEqual([e["payload"]["seq"] for e in events],list(range(1,len(events)+1)))
            self.assertTrue(all(datetime.fromisoformat(e["recorded_at"]).utcoffset().total_seconds()==0 for e in events))
            self.assertEqual(events,[json.loads(x) for x in (target/"diagnosis_trace.jsonl").read_text(encoding="utf-8").splitlines()])
            for kind in ("diagnosis_started","action_plan_created","model_started","model_finished","route_decision",
                         "replay_requested","replay_returned","step_analysis","diagnosis_completed","ctbench_scored","diagnosis_stopped"):
                self.assertIn(kind,doc["event_counts"])
            self.assertEqual(doc["event_counts"]["model_finished"],4)
            replay=next(e["payload"] for e in events if e["kind"]=="replay_returned")
            self.assertEqual((replay["step"],replay["status"],replay["actual_device"]),(1,"success","Lab_Node_A"))
            self.assertIn("Strict local F1: 1.0",(target/"diagnosis_trace.md").read_text(encoding="utf-8"))

    def test_failed_run_preserves_partial_trace(self):
        with tempfile.TemporaryDirectory(prefix="tr_") as tmp:
            d=Path(tmp)
            r=trace.Trace(); r.bind(d,"failed-fixture",question=1,max_steps=8)
            with self.assertRaises(ValueError), trace.use_trace(r), trace.model_observation("fault_summary"):
                raise ValueError("do not log error body")
            r.finalize(exception="ValueError")
            data=(d/"diagnosis_trace.json").read_text(encoding="utf-8")
            self.assertNotIn("do not log error body",data)
            self.assertEqual(json.loads(data)["status"],"FAILED")


if __name__ == "__main__":
    unittest.main()
