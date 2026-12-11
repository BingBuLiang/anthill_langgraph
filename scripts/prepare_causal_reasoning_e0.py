"""Build E0 decision inputs from archived SDK bodies; there is no live entrypoint."""

import argparse
import asyncio
import json
import os
import re
import tarfile
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import httpx
from openai import AsyncOpenAI

from anthill.case.diagnosis_trace import runtime_source_identity
from anthill.ctbench.session import CTBenchReadPolicy, capture_commands

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / ".anthill/ctbench/20261210-123608-Q37"
TAR = ROOT.parent / "20261210-123608-Q37.tar"
TAR_SHA = "4ea19b1db8f43b183d7f5097bea7171b33f549e4d6e4c816a71c36214df4fb86"
CUTS = {
    "A1": (15, "8da9673f01a392015281f932ea14ea79d71c1ff132c7de7f42612110d5fa516f"),
    "B0": (16, "35fe4836130ddb6c850ae3f316baaa0d2f7157fff894a061fb2a0beeb7a9c77c"),
}
QUESTION = (
    "Independently assess whether the assigned mechanism explains the reported failure.\n"
    "Distinguish established local facts from causal links that remain unverified."
)
IMPACT = (
    "Determine whether the mechanism should be retained, rejected, or left unresolved\n"
    "on the available evidence."
)
B2 = (
    "Even if the observed anomaly is real, what condition could make it irrelevant\n"
    "to the reported failure? Prioritize evidence that can resolve that condition."
)
B3 = (
    "Address translation can change the destination used for a return-path routing\n"
    "lookup. The existence of translation rules alone does not establish that a\n"
    "particular flow was translated."
)
FORBIDDEN = re.compile(
    r"standard_answer|ground[_ ]truth|EXPECTED=REFUTED|EXPECTED=SUPPORTED|"
    r"DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED|REPORT:4f5f56fdbbb6608884b784ad",
    re.I,
)


def wire(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode()


def digest(b):
    return sha256(b).hexdigest()


def read(p):
    return json.loads(p.read_bytes())


def change_paths(a, b, path=""):
    if type(a) is not type(b):
        return [path]
    if isinstance(a, list) and len(a) == len(b):
        return [
            p
            for i, (x, y) in enumerate(zip(a, b, strict=True))
            for p in change_paths(x, y, f"{path}/{i}")
        ]
    if isinstance(a, dict) and a.keys() == b.keys():
        return [p for k in a for p in change_paths(a[k], b[k], f"{path}/{k}")]
    if isinstance(a, str) and path.endswith("/content"):
        try:
            x, y = json.loads(a), json.loads(b)
        except (ValueError, TypeError):
            pass
        else:
            if isinstance(x, dict) and isinstance(y, dict):
                return change_paths(x, y, path)
    return [] if a == b else [path]


def variant(base, key):
    body = deepcopy(base)
    if key == "B1":
        user = json.loads(body["messages"][-1]["content"])
        user["goal"].update(question=QUESTION, expected_decision_impact=IMPACT)
        body["messages"][-1]["content"] = wire(user).decode()
    if key in ("B2", "B3"):
        body["messages"][0]["content"] += "\n\n" + (B2 if key == "B2" else B3)
    return body


def check_pairs(body):
    pending = []
    for row in body["messages"]:
        if row["role"] == "assistant":
            assert not pending
            pending = [a["id"] for a in row.get("tool_calls", ())]
            assert len(pending) == len(set(pending))
        elif row["role"] == "tool":
            assert pending and pending.pop(0) == row["tool_call_id"]
        else:
            assert not pending
    assert not pending


def restore_native_argument_encoding(body, trace):
    # SDK audit normalizes JSON tool argument strings. The private interaction
    # archive holds the original string; restore only if decoded data is equal.
    ids = {call["id"] for row in body["messages"] for call in row.get("tool_calls", ())}
    raw_args = {}
    private = RUN / "state.sqlite3.model_debug"
    for row in trace:
        if row["kind"] != "diagnosis_interaction_assistant_received":
            continue
        meta = row["payload"]
        if meta["invocation"] not in {f"diagnosis:{i}" for i in range(6)}:
            continue
        ref = meta["record"]
        path = (private / ref["ref"]).resolve()
        assert path.is_relative_to(private.resolve())
        with path.open("rb") as stream:
            stream.seek(ref["record_offset"])
            record = stream.read(ref["record_bytes"])
        assert digest(record) == ref["record_sha256"]
        event = json.loads(record)
        assert event["binding"]["invocation"] == meta["invocation"]
        for call in event["payload"]["tool_calls"]:
            if call["id"] in ids:
                assert call["id"] not in raw_args
                raw_args[call["id"]] = call["function"]["arguments"]
    assert ids == raw_args.keys()
    for row in body["messages"]:
        for call in row.get("tool_calls", ()):
            original = raw_args[call["id"]]
            assert json.loads(original) == json.loads(call["function"]["arguments"])
            call["function"]["arguments"] = original
    return len(ids)


def original_witness(body, historical):
    # Within this process only: verify the masked excerpt against its historical
    # digest. Never mock, send, print, or persist the rehydrated bytes.
    original = deepcopy(body)
    user = json.loads(original["messages"][-1]["content"])
    redactions = []
    for i, w in enumerate(user["evidence_working_set"]):
        if "<redacted>" not in w["text"]:
            continue
        [path] = (RUN / "state.sqlite3.raw_outputs").glob("*/sha256/*/" + w["blob_digest"])
        raw = path.read_bytes()
        assert digest(raw) == w["blob_digest"]
        part = raw[w["start_byte"] : w["end_byte"]]
        assert digest(part) == w["slice_digest"]
        redactions.append(
            {
                "window": i,
                "count": w["text"].count("<redacted>"),
                "original_bytes": len(part),
                "redacted_bytes": len(w["text"].encode()),
            }
        )
        w["text"] = part.decode()
    original["messages"][-1]["content"] = wire(user).decode()
    recomputed = wire(original)
    return {
        "redactions": redactions,
        "offline_private_bytes": len(recomputed),
        "offline_private_sha256": digest(recomputed),
        "original_wire_exact": digest(recomputed) == historical,
    }


async def mock_sdk(body):
    sent = []

    def capture(req):
        assert req.url.host == "invalid.invalid"
        assert req.url.path == "/v1/chat/completions" and req.method == "POST"
        sent.append(req.content)
        return httpx.Response(
            200,
            json={
                "id": "e0-mock",
                "object": "chat.completion",
                "created": 1,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "mock"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with AsyncOpenAI(
        api_key="e0-offline",
        base_url="https://invalid.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(capture), trust_env=False, follow_redirects=False
        ),
    ) as client:
        fields = dict(body)
        thinking = fields.pop("thinking")
        await client.chat.completions.create(**fields, extra_body={"thinking": thinking})
    [actual] = sent
    assert json.loads(actual) == body
    return actual


def action_inventory(bodies):
    data = ROOT / "CTBench_question/37"
    catalog = capture_commands(data)
    policy = CTBenchReadPolicy(catalog, 37)
    output = {}
    cs = "BJHQ_CSR1000V_GW_01"
    config = data / cs / "show_running-config.txt"
    assert config.is_file() and config.stat().st_size > 0
    for key, body in bodies.items():
        user = json.loads(body["messages"][-1]["content"])
        ctx = user.get("context", user.get("context_pack"))
        if key == "A1":
            shown = {device: list(commands) for device, commands in catalog.items()}
            allowed_devices = ctx["task_constraints"]["readable_devices"]
            assert "static_replay" not in (ctx.get("authorized_investigation") or {})
        else:
            shown = {}
            for row in user["executable_read_targets"]["READ_CLI"]:
                shown.setdefault(row["device"], []).append(row["args"]["command"])
            allowed_devices = [row["device"] for row in user["exact_targets"]]
            assert set(shown) == set(allowed_devices)
        rows = []
        for device, commands in shown.items():
            assert device in allowed_devices
            for command in commands:
                admit = policy.admit(
                    device=device, platform="ctbench-" + command.split()[0], command=command
                )
                # Use precisely the production file-catalog convention.
                filename = command.replace(" | ", "___").replace(" ", "_") + ".txt"
                capture = data / device / filename
                if not capture.is_file():
                    # Corpus folders are case-insensitive by design; compare normalized names.
                    captures = [p for p in data.iterdir() if p.name.upper() == device]
                    if len(captures) == 1:
                        capture = captures[0] / filename
                rows.append(
                    {
                        "device": device,
                        "command": command,
                        "policy": admit.admitted,
                        "file_available": capture.is_file() and capture.stat().st_size > 0,
                    }
                )
        assert any(
            x["device"] == cs
            and x["command"] == "show running-config"
            and x["policy"]
            and x["file_available"]
            for x in rows
        )
        assert not policy.admit(
            device=cs, platform="ctbench-show", command="show running-config | include ip nat"
        ).admitted
        assert not any(
            re.search(r"\b(capture|translations|tcpdump|session table)\b", x["command"])
            for x in rows
        )
        output[key] = {
            "readable_devices": allowed_devices,
            "counts": Counter(x["device"] for x in rows),
            "commands": rows,
            "windows": [
                {
                    k: w.get(k)
                    for k in (
                        "device",
                        "command",
                        "evidence_ref",
                        "observation_id",
                        "start_byte",
                        "end_byte",
                        "captured_bytes",
                        "coverage",
                        "capture_complete",
                        "epoch_match",
                        "truncated",
                        "window_limited",
                    )
                }
                for w in user["evidence_working_set"]
            ],
            "other_observations": [
                {
                    k: x.get(k)
                    for k in (
                        "device",
                        "command",
                        "observation_id",
                        "raw_archive_status",
                        "raw_output_refs",
                    )
                }
                for x in ctx["observation_summary"]
                if x.get("observation_id")
                not in {w["observation_id"] for w in user["evidence_working_set"]}
            ],
            "resources": user.get(
                "remaining_after_planned_dispatch", user.get("progress", {}).get("remaining_budget")
            ),
            "skills": [x["skill_id"] for x in ctx["skill_catalog"]],
        }
    return output, {"bytes": config.stat().st_size, "sha256": digest(config.read_bytes())}


def save(directory, name, data):
    fn = directory / name
    with os.fdopen(os.open(fn, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
        out.write(data)


async def main(output):
    assert digest(TAR.read_bytes()) == TAR_SHA
    prefix = RUN.relative_to(ROOT)
    summary = RUN / (RUN.name + ".json")
    trace = read(summary)["diagnosis_trace"]
    historical = trace[0]["payload"]["runtime"]
    signatures, bodies = {}, {}
    with tarfile.open(TAR) as tar:
        assert tar.extractfile(str(summary.relative_to(ROOT))).read() == summary.read_bytes()
        for key, (n, expected) in CUTS.items():
            rel = f"sdk/{n:04d}-request.json"
            record = RUN / rel
            local = record.read_bytes()
            assert local == tar.extractfile(str(prefix / rel)).read()
            artifact = json.loads(local)
            assert artifact["body_sha256"] == expected
            body = artifact["body"]
            check_pairs(body)
            assert json.loads(body["messages"][-1]["content"]).get("feedback") is None
            assert not FORBIDDEN.search(wire(body).decode())
            trace_rows = [
                x["kind"] for x in trace if x["payload"].get("sdk_body_sha256") == expected
            ]
            assert trace_rows == ["llm_started", "model_response_acknowledged", "llm_finished"]
            restored_args = restore_native_argument_encoding(body, trace) if key == "A1" else 0
            bodies[key] = body
            signatures[key] = {
                "source_file": rel,
                "source_file_sha256": digest(local),
                "historical_sha256": expected,
                "historical_bytes": artifact["body_bytes"],
                "components": artifact["components"],
                "native_argument_spellings_restored": restored_args,
                **original_witness(body, expected),
            }
    actions, capture = action_inventory(bodies)
    assert all(s["original_wire_exact"] for s in signatures.values())
    expected_paths = {
        "B1": [
            "/messages/1/content/goal/expected_decision_impact",
            "/messages/1/content/goal/question",
        ],
        "B2": ["/messages/0/content"],
        "B3": ["/messages/0/content"],
    }
    for key in expected_paths:
        bodies[key] = variant(bodies["B0"], key)
        assert change_paths(bodies["B0"], bodies[key]) == expected_paths[key]
    manifest = {
        "tar_sha256": TAR_SHA,
        "summary_sha256": digest(summary.read_bytes()),
        "snapshots": signatures,
        "historical_source": historical,
        "current_source": runtime_source_identity(),
        "actions": actions,
        "csr_capture": capture,
        "requests": {},
    }
    for key, body in bodies.items():
        assert not FORBIDDEN.search(wire(body).decode())
        actual = await mock_sdk(body)
        manifest["requests"][key] = {
            "diff_from_B0": expected_paths.get(key, [] if key == "B0" else None),
            "canonical_sha256": digest(wire(body)),
            "mock_wire_sha256": digest(actual),
            "mock_bytes": len(actual),
            "mock_fields": list(json.loads(actual)),
            "message_roles": [x["role"] for x in body["messages"]],
            "menu": [x["function"]["name"] for x in body["tools"]],
            "system_sha256": digest(body["messages"][0]["content"].encode()),
            "tools_sha256": digest(wire(body["tools"])),
            "decode_comparison": "EXACT_ARCHIVE_PROJECTION_CONTROLLED_DIFF",
            "live_eligible": False,
        }
    assert (
        manifest["historical_source"]["package_sha256"]
        == manifest["current_source"]["package_sha256"]
    )
    if output is not None:
        output.mkdir(mode=0o700)
        for key, body in bodies.items():
            save(output, key + ".json", wire(body))
        save(output, "manifest.json", wire(manifest))
    print(
        json.dumps(
            {k: v for k, v in manifest.items() if k != "actions"}, ensure_ascii=False, indent=2
        )
    )
    print(
        "Command checks:",
        {
            k: {
                "shown": len(v["commands"]),
                "policy": sum(x["policy"] for x in v["commands"]),
                "files": sum(x["file_available"] for x in v["commands"]),
            }
            for k, v in actions.items()
        },
    )
    for k, v in actions.items():
        print(
            "Missing captures:",
            k,
            [(x["device"], x["command"]) for x in v["commands"] if not x["file_available"]],
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, help="Optional new private directory; never overwrites."
    )
    asyncio.run(main(parser.parse_args().output))
