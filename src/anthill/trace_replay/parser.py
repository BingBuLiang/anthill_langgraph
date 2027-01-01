"""Read a closed, single-case CTBench archive. Never initialize Anthill."""

import hashlib
import json
import sqlite3
from contextlib import closing


def load(path):
    return json.loads(path.read_bytes())


def archived_text(root, ref):
    digest = ref["digest"]
    if len(digest) != 64 or not all(c in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid raw digest")
    (path,) = root.glob(f"state.sqlite3.raw_outputs/*/sha256/{digest[:2]}/{digest}")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Damaged archive {digest}")
    return data.decode("utf-8")


def parse(root):
    result = load(root / (root.name + ".json"))
    case = result["case_id"]
    wal = root / "state.sqlite3-wal"
    if wal.exists() and wal.stat().st_size:
        raise ValueError("Use a closed archive with checkpointed SQLite")
    uri = (root / "state.sqlite3").resolve().as_uri()
    with closing(sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)) as db:
        events = list(
            db.execute(
                "SELECT sequence,payload FROM diagnosis_events WHERE case_id=? ORDER BY sequence",
                (case,),
            )
        )
        if [(i, json.loads(row)) for i, row in events] != list(
            enumerate(result["diagnosis_trace"], 1)
        ):
            raise ValueError("SQLite and exported timeline differ")
        tables = {
            name: [
                json.loads(row)
                for (row,) in db.execute(f"SELECT payload FROM {name} WHERE case_id=?", (case,))
            ]
            for name in (
                "observations",
                "evidence",
                "topology_nodes",
                "topology_edges",
                "evidence_invalidations",
            )
        }
    if tables["evidence_invalidations"]:
        raise ValueError("Unsupported invalidation history")
    for obs in tables["observations"]:
        obs["streams"] = {
            ref["stream"]: archived_text(root, ref)
            for ref in (obs.get("raw_output_refs") or obs.get("outputs") or ())
        }
    return result, tables, load(root / "public_question.json")


def sdk(root, index, phase):
    file = root / "sdk" / f"{index:04}-{phase}.json"
    return load(file) if file.is_file() else None


def attach_request(event, sample, digest):
    """The audit envelope hashes the wire before optional redaction/normalization."""
    if not sample or not digest or sample.get("body_sha256") != digest:
        event["request_gap"] = "没有对应请求归档" if not sample else "归档与请求摘要不匹配"
        return
    event["audit"] = {
        key: sample[key] for key in ("body_bytes", "body_sha256", "components", "wire_verified") if key in sample
    }
    body = sample.get("body")
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        event["request_gap"] = sample.get("body_status") or "归档未保留消息正文"
        return
    compact = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    event["audit"]["compact_matches_wire"] = hashlib.sha256(compact).hexdigest() == digest
    event["request"] = body


def dsh_request(root, index, actor, digest):
    """Only decode the original request after matching the recorded wire bytes."""
    if not actor or not actor.isalnum():
        return None
    path = root / "sdk" / f"{index:04}-{actor}.request.json"
    if not path.is_file():
        return None
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        return None
    try:
        body = json.loads(data)
    except ValueError:
        return None
    return dict(body=body, body_sha256=digest, body_bytes=len(data), wire_verified=True)
