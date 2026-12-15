"""Keep source sequence and separate wire attempts from recorded effects."""

import hashlib
import json
from collections import Counter

from .parser import attach_request, sdk

ROLES = {"diagnosis.scoping": "Scoping", "diagnosis.general": "GDA", "diagnosis.verifier": "HVA"}
MESSAGES = {
    "scoping_result": ("交接返回", "Scoping", "GDA"),
    "scoping_diagnosis_context": ("交接上下文", "Scoping", "GDA"),
    "verification_requested": ("REQUEST", "GDA", "HVA"),
    "verification_assignment": ("委托绑定", "GDA", "HVA"),
    "verification_started": ("开始验证", "GDA", "HVA"),
    "verification_report": ("提交报告", "HVA", "GDA"),
    "verification_report_available": ("REPORT", "HVA", "GDA"),
    "verification_report_delivered": ("报告交付", "HVA", "GDA"),
}
READS = {"scoping_read", "diagnosis_read", "verification_read"}


def normalize(root, trace):
    rounds = Counter()
    calls = {
        e["payload"]["invocation"]: i
        for i, e in enumerate((x for x in trace if x["kind"] == "llm_started"), 1)
    }
    role = "Host"
    call = 0
    tools = {}
    for step, raw in enumerate(trace, 1):
        k, p = raw["kind"], raw["payload"]
        e = dict(step=step, kind=k, time=raw["recorded_at"], raw=raw, changes=[])
        if k == "llm_started":
            call += 1
            role = ROLES[p["role"]]
            rounds[role] += 1
            req = sdk(root, call, "request")
            attach_request(e, req, p.get("sdk_body_sha256"))
            tools = {}
        if k == "llm_finished":
            res = sdk(root, call, "response")
            if res:
                if (
                    hashlib.sha256(res["body"]["id"].encode()).hexdigest()
                    != p["response_id_sha256"]
                ):
                    raise ValueError(f"SDK response mismatch #{step}")
                e["response"] = res["body"]
                for tool in res["body"]["choices"][0]["message"].get("tool_calls", []):
                    fn = tool["function"]
                    try:
                        args = json.loads(fn["arguments"])
                    except json.JSONDecodeError:
                        args = fn["arguments"]
                    tools[tool["id"]] = dict(name=fn["name"], args=args)
                e["attempts"] = list(tools.values())
            elif p["outcome"] == "RECEIVED":
                raise ValueError(f"Missing SDK response #{step}")
        if k == "native_tool_arguments":
            e["tool"] = tools[p["call_id"]]
            if e["tool"]["name"] != p["tool"]:
                raise ValueError(f"Tool mismatch #{step}")
        if k in MESSAGES:
            e["message"] = MESSAGES[k]
        if k in READS:
            e["read"] = [p["request"]["device"], p["request"]["args"]["command"]]
        if k == "diagnosis_turn" and p["action"]["kind"] == "CONCLUDE":
            e["submission"] = p["host_admission"]
        if (
            k == "diagnosis_correction" and not p.get("accepted")
        ) or k == "verification_model_failure":
            e["failure"] = p.get("code", "REJECTED")
        actor = str(p.get("actor", "")).split(":")[0]
        agent = ROLES.get(p.get("role")) or ROLES.get(actor)
        if not agent:
            if k in (
                "verification_requested",
                "verification_report_delivered",
                "scoping_diagnosis_context",
            ):
                agent = "GDA"
            elif k.startswith("verification_") or actor == "assignment":
                agent = "HVA"
            elif k.startswith("diagnosis_") and k not in ("diagnosis_started", "diagnosis_stopped"):
                agent = "GDA"
            else:
                agent = role
        index = calls.get(p.get("invocation") or p.get("invocation_id"))
        if (
            not index
            and agent == role
            and k
            not in {
                "evidence_carry_revalidated",
                "evidence_feedback_revalidated",
                "diagnosis_read_context",
                "evidence_handoff_access",
                "evidence_visible_range_revalidated",
            }
        ):
            index = call
        e.update(
            agent=agent,
            call=index,
            turn=rounds[agent] + int(bool(index and index > call)),
            result=e.get("failure")
            or e.get("submission")
            or p.get("code")
            or p.get("status")
            or p.get("outcome")
            or p.get("parse_outcome")
            or p.get("operation")
            or "",
        )
        yield e
