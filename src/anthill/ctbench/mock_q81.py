"""Offline Q81 model fixture. Reads only model-visible messages, never the benchmark."""

import json

from anthill.host.history import GENERAL, SCOPING, VERIFIER

SEARCH = "grep -rnF --include=display_current-configuration.txt 'ip address 40.1.1.20 ' ."
GAP = "The endpoint configuration alone does not establish a routing or port fault."


class Q81Model:
    def __init__(self):
        self.steps = {SCOPING: self.scope(), GENERAL: self.diagnose(), VERIFIER: self.verify()}

    def interpret(self, question):
        report = "Ping from Site3 area Site3-Leaf-PC-01 to Site2 area 40.1.1.20 is unreachable"
        if report not in question:
            raise ValueError("Expected the offline Q81 report")
        return dict(symptoms=[dict(
            description=report, source_quote=report, object_hints=["Site3-Leaf-PC-01", "40.1.1.20"],
        )])

    def __call__(self, role, request):
        content = request["messages"][-1]["content"][0]
        if content["type"] == "tool_result":
            reply = json.loads(content["content"][0]["text"])
            if reply.get("status") == "FAILED" or reply.get("outcome") == "REJECTED":
                raise ValueError(f"Mock action was rejected: {reply}")
        else:
            reply = json.loads(content["text"])
        if reply.get("exit_code", 0) or reply.get("truncated") or reply.get("timed_out"):
            raise ValueError("Incomplete Q81 mock search")
        step = self.steps[role]
        if content["type"] == "text" and len(request["messages"]) == 1:
            next(step)
        return step.send(reply)

    def scope(self):
        yield
        hit = yield "bash", dict(purpose="Locate the destination device.", command=SEARCH)
        path, line, _ = hit["output"].splitlines()[0].split(":", 2)
        path = path.removeprefix("./")
        yield (
            "record_topology",
            dict(
                sources=["task:question"],
                basis="unresolved",
                note="Check destination attachment.",
                nodes=[dict(id=path.split("/")[0].upper(), type="device")],
            ),
        )
        saved = yield "record_evidence", dict(path=path, line_ranges=[[int(line), int(line)]])
        yield "handoff", dict(receiver="GDA", references=[saved["evidence_refs"][0]["ref"]])
        yield "Yield"

    def diagnose(self):
        task = yield
        refs = task["messages"][0].get("references", [])
        scan = yield (
            "bash",
            dict(
                purpose="Check capture coverage and locate endpoint configurations.",
                command="find . -type f | wc -l; " + SEARCH + " | tee /workspace/work/hits",
            ),
        )
        if refs:
            ref = refs[0]
        else:
            path, line, _ = scan["output"].splitlines()[1].split(":", 2)
            saved = yield (
                "record_evidence",
                dict(path=path.removeprefix("./"), line_ranges=[[int(line), int(line)]]),
            )
            ref = saved["evidence_refs"][0]["ref"]
        yield "read_evidence", dict(evidence_id=ref)
        update = yield (
            "update_hypothesis",
            dict(
                hypotheses=[
                    dict(
                        mechanism="A down destination interface may prevent reachability.",
                        sources=[ref],
                    )
                ]
            ),
        )
        yield (
            "request",
            dict(receiver=VERIFIER, hypothesis=update["hypotheses"][0]["ref"].split("@")[0]),
        )
        report = yield "Yield"
        if not any(m.get("primitive") == "REPORT" for m in report["messages"]):
            raise ValueError("Missing verification report")
        saved_hits = yield (
            "bash",
            dict(
                purpose="Compare saved endpoint matches after verification.",
                command="cat /workspace/work/hits",
            ),
        )
        if saved_hits["output"] != scan["output"].partition("\n")[2]:
            raise ValueError("Private analysis did not survive session resumption")
        saved = yield (
            "save_diagnosis",
            dict(
                kind="PARTIAL",
                summary="Destination address found in configuration.",
                sources=[ref],
                unresolved=[GAP],
            ),
        )
        yield (
            "finish_diagnosis",
            dict(results=[saved["result_ref"]], reason="INSUFFICIENT_EVIDENCE", unresolved=[GAP]),
        )
        yield "Yield"

    def verify(self):
        task = yield
        request = task["messages"][0]
        hit = yield (
            "bash",
            dict(
                purpose="Independently verify the destination address assignment.",
                command="test ! -e /workspace/work/hits && " + SEARCH,
            ),
        )
        path, line, _ = hit["output"].splitlines()[0].split(":", 2)
        saved = yield (
            "record_evidence",
            dict(path=path.removeprefix("./"), line_ranges=[[int(line), int(line)]]),
        )
        ref = saved["evidence_refs"][0]["ref"]
        evidence = yield "read_evidence", dict(evidence_id=ref)
        if evidence["text"].split() != ["ip", "address", "40.1.1.20", "255.255.255.0"]:
            raise ValueError("Q81 endpoint fixture no longer matches the authorized capture")
        claim = yield (
            "update_claim",
            dict(
                claims=[
                    dict(
                        statement="40.1.1.20 is configured with mask 255.255.255.0.", sources=[ref]
                    )
                ]
            ),
        )
        yield (
            "report",
            dict(
                request_id=request["message_id"],
                references=[claim["claims"][0].split("@")[0]],
                coverage="PARTIAL",
                verdict="UNDETERMINED",
                reason=GAP,
            ),
        )
        yield "Yield"
