"""Offline only. Real SDK + native agent loop, synthetic provider, real SQLite tools."""

import asyncio
import json
import os
import secrets
import sys
import tempfile
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from deepseek_harness import DeepSeekHarness
from scenario import CASE, Scenario

from anthill.host.history import GENERAL, SCOPING, VERIFIER
from anthill.host.workspace import Workspace

HERE = Path(__file__).resolve().parent


def completion(n, action, tokens):
    def event(kind, **fields):
        return f"event: {kind}\ndata: {json.dumps(dict(type=kind, **fields))}\n\n"

    yield event(
        "message_start",
        message=dict(
            id=f"msg_{n}",
            type="message",
            role="assistant",
            model="deepseek-v4-flash",
            content=[],
            stop_reason=None,
            stop_sequence=None,
            usage=dict(input_tokens=tokens, output_tokens=0),
        ),
    )
    if isinstance(action, str):
        block = dict(type="text", text="")
        delta = dict(type="text_delta", text=action)
        reason = "end_turn"
    else:
        name, args = action
        block = dict(type="tool_use", name=name, id=f"tool_{n}", input={})
        delta = dict(type="input_json_delta", partial_json=json.dumps(args))
        reason = "tool_use"
    yield event("content_block_start", index=0, content_block=block)
    yield event("content_block_delta", index=0, delta=delta)
    yield event("content_block_stop", index=0)
    yield event(
        "message_delta",
        delta=dict(stop_reason=reason, stop_sequence=None),
        usage=dict(output_tokens=20),
    )
    yield event("message_stop")


def bash(command):
    return "bash", dict(command=command)


def steps():
    yield (
        SCOPING,
        [
            bash("cat LEFT/ip_addr.txt; echo private-s >/workspace/work/check"),
            (
                "record_topology",
                dict(
                    sources=["task:question"],
                    basis="unresolved",
                    note="Check adjacency.",
                    nodes=[dict(id=n, type="device") for n in ("LEFT", "RIGHT")],
                    relations=[dict(source="LEFT", relation="connected_to", target="RIGHT")],
                ),
            ),
            ("record_evidence", dict(path="LEFT/ip_addr.txt", line_ranges=[[1, 1]])),
            ("handoff", dict(receiver="GDA", references=["E1"])),
        ],
    )
    yield (
        GENERAL,
        [
            bash(
                "test ! -f /workspace/work/check && "
                "echo private-g >/workspace/work/check && grep -rn DOWN ."
            ),
            ("record_evidence", dict(path="LEFT/ip_addr.txt", line_ranges=[[1, 1]])),
            ("read_evidence", dict(evidence_id="E1")),
            (
                "update_hypothesis",
                dict(hypotheses=[dict(mechanism="Link state blocks delivery.", sources=["E1"])]),
            ),
            ("request", dict(receiver=VERIFIER, hypothesis="H1")),
        ],
    )
    yield (
        VERIFIER,
        [
            bash(
                "test ! -f /workspace/work/check && "
                "echo private-v >/workspace/work/check && cat LEFT/ip_addr.txt"
            ),
            ("read_evidence", dict(evidence_id="E1")),
            (
                "update_claim",
                dict(claims=[dict(statement="The link is reported down.", sources=["E1"])]),
            ),
            (
                "report",
                dict(
                    request_id="",
                    references=["C1"],
                    coverage="PARTIAL",
                    verdict="SUPPORTED",
                    reason="State only.",
                ),
            ),
        ],
    )
    yield (
        GENERAL,
        [
            bash("cat /workspace/work/check"),
            (
                "update_hypothesis",
                dict(
                    hypotheses=[dict(ref="H1@1", mechanism="Local link state blocks transmission.")]
                ),
            ),
            ("request", dict(receiver=VERIFIER, hypothesis="H1")),
        ],
    )
    yield (
        VERIFIER,
        [
            bash("cat /workspace/work/check"),
            ("read_evidence", dict(evidence_id="E1")),
            ("update_claim", dict(claims=[dict(statement="Link status is down.", sources=["E1"])])),
            (
                "report",
                dict(
                    request_id="",
                    references=["C2"],
                    coverage="PARTIAL",
                    verdict="SUPPORTED",
                    reason="State only.",
                ),
            ),
        ],
    )
    yield (
        GENERAL,
        [
            bash("cat /workspace/work/check"),
            (
                "save_diagnosis",
                dict(
                    kind="PARTIAL",
                    summary="Link down.",
                    sources=["E1"],
                    unresolved=["Cause unknown."],
                ),
            ),
        ],
    )


async def probe(root, trace):
    ws = Workspace(CASE)
    scenario = Scenario(root, ws)
    loop = asyncio.get_running_loop()
    requests = []
    summaries = []
    notifications = []
    usage = []
    sessions = {}
    failures = []
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                wire = self.rfile.read(int(self.headers["Content-Length"]))
                body = json.loads(wire)
                if (
                    self.path == callback
                    and pending
                    and (body.get("name"), body.get("args")) == tuple(pending)
                    and body.get("call_id")
                ):
                    assert body["name"] in scenario.menu
                    pending.clear()
                    result = asyncio.run_coroutine_threadsafe(
                        scenario.invoke(**body, wire=requests[-1]), loop
                    ).result(15)
                    payload = json.dumps(result)
                    mime = "application/json"
                elif self.path == callback + "/v1/messages" and len(requests) < 32:
                    assert not pending
                    assert not any(k.startswith("dsh_") for k in body)
                    tokens = (len(wire) + 2) // 3
                    if failures or sum(usage) + tokens + body["max_tokens"] > 1200000:
                        self.send_error(403)
                        return
                    usage.append(tokens + 20)
                    compact = "CONTEXT CHECKPOINT COMPACTION" in str(body["messages"][-1])
                    print("model", actor, len(wire), compact, flush=True)
                    if not compact:
                        assert {t["name"] for t in body["tools"]} == scenario.menu.keys()
                        assert scenario.roles.get(role).instructions.strip() in body["system"]
                    else:
                        summaries.append(len(requests))
                    requests.append(wire)
                    action = "CHECKPOINT-R1" if compact else script.pop(0)
                    if not isinstance(action, str):
                        pending.extend(action)
                    payload = "".join(completion(len(requests), action, tokens))
                    responses.append(payload)
                    mime = "text/event-stream"
                else:
                    self.send_error(403)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.end_headers()
                self.wfile.write(payload.encode())
            except Exception as exc:
                failures.append(exc)
                self.send_error(403)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    patch = root / "patch.yml"
    patch.write_text(
        (HERE / "isolated.yml")
        .read_text()
        .replace("PLUGIN_PATH", json.dumps(str(HERE / "bridge.mjs")))
    )
    try:
        for role, script in steps():
            prompt = scenario.prepare(role)
            actor = scenario.actor
            if role == VERIFIER:
                script[-1][1]["request_id"] = scenario.events[0]["message"]["message_id"]
            resumed = actor in sessions
            if resumed:
                old, callback = sessions[actor]
                await asyncio.to_thread(old.close)
                sdk = DeepSeekHarness(old.config)
                sessions[actor] = (sdk, callback)
                await asyncio.to_thread(sdk.resume_session, actor)
            else:
                callback = "/" + secrets.token_hex(32)
                home = root / actor
                home.mkdir()
                sdk = DeepSeekHarness(
                    dsh_bin=os.environ["DSH_BIN"],
                    profile="sdk-minimal",
                    cwd=str(home),
                    dsh_home=str(home / "home"),
                    patches=(str(patch),),
                    base_url=base + callback + "/v1",
                    api_key="offline-only",
                    max_tokens=6000,
                    request_timeout_seconds=10,
                    env=dict(
                        HOME=str(home),
                        ANTHILL_MENU=json.dumps(list(scenario.menu.values())),
                        ANTHILL_CALLBACK=base + callback,
                        DSH_SYSTEM_PROMPT=scenario.roles.get(role).instructions,
                    ),
                )
                sessions[actor] = (sdk, callback)
            sdk, callback = sessions[actor]
            before = len(requests)
            pending = []
            script.append("Yield")
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    sdk.run,
                    prompt,
                    session_id=actor,
                    on_notification=lambda n: notifications.append(asdict(n)),
                ),
                25,
            )
            if failures:
                raise failures[0]
            assert (
                len([e for e in result.events if e["type"] == "tool/call"])
                == len(requests) - before - 1
            )
            assert not pending and not script and result.final_response == "Yield", str(
                result.events
            )[-500:]

            messages = json.loads(requests[before])["messages"]
            assert messages[-1]["content"][0]["text"] == prompt
            if resumed:
                text = json.loads(requests[before + 1])["messages"][-1]["content"][0]["content"][0][
                    "text"
                ]
                assert json.loads(text)["output"] == (
                    "private-v\n" if role == VERIFIER else "private-g\n"
                )
            if role == VERIFIER and resumed:
                assert b"private-v" in requests[-1] and "H1@2" in prompt
            if role == GENERAL and resumed:
                assert b"grep -rn DOWN" in requests[before]
                assert b"private-g" in requests[-1]
            print("idle", actor, len(result.events))
        assert len(sessions) == 3 and "private-g" in requests[-1].decode()
        for text in ("padding " * 65000, "Continue after compression"):
            script = ["Yield"]
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    sdk.run,
                    text,
                    session_id=actor,
                    on_notification=lambda n: notifications.append(asdict(n)),
                ),
                25,
            )

            if failures:
                raise failures[0]
            assert result.final_response == "Yield", str(result.events)[-500:]
        print("summary indices", summaries)
        print(
            "requests",
            len(requests),
            "notifications",
            len(notifications),
            "synthetic tokens",
            sum(usage),
        )
        if trace:
            trace.mkdir(mode=0o700)
            (trace / "requests.jsonl").write_bytes(b"\n".join(requests) + b"\n")
            (trace / "responses.jsonl").write_text("".join(json.dumps(x) + "\n" for x in responses))
            (trace / "notifications.jsonl").write_text(
                "".join(json.dumps(n) + "\n" for n in notifications)
            )
        assert len(summaries) == 1 and b"CHECKPOINT-R1" in requests[-1]
        assert len(requests[-1]) < len(requests[summaries[0]]) // 2
    finally:
        for sdk, _ in sessions.values():
            await asyncio.to_thread(sdk.close)
        server.shutdown()
        server.server_close()
        await ws.retire({})
        ws.temp.cleanup()


if __name__ == "__main__":
    env = {k: os.environ[k] for k in ("PATH", "DSH_BIN")}
    os.environ.clear()
    os.environ.update(env)
    binary = Path(env["DSH_BIN"]).resolve(strict=True)
    manifest = json.loads((binary.parents[1] / "package.json").read_text())
    if (manifest["name"], manifest["version"]) != ("@deepseek-ai/dsh", "0.4.0-rc.2"):
        raise RuntimeError("Expected the tested @deepseek-ai/dsh 0.4.0-rc.2")
    with tempfile.TemporaryDirectory() as tmp:
        if not __debug__:
            raise RuntimeError("Run with assertions enabled")
        asyncio.run(
            asyncio.wait_for(
                probe(Path(tmp), Path(sys.argv[1]) if len(sys.argv) > 1 else None), 100
            )
        )
