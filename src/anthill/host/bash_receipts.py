"""Match acknowledged SDK output to original bytes. No command or shell syntax input."""

import json
import re
from collections import Counter
from hashlib import sha256
from io import BytesIO

from anthill.evidence.anchors import window_ref
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, RawOutputError
from anthill.host.knowledge_files import evidence_body, evidence_line


def _grep_labels(index, paths):
    # grep -nH and its context lines. Paths are hints only, never proof of access.
    labels = {}
    for shown in list(index):
        match = re.match(rb"(?:\./)?([^:\n]+?)([:\-])([1-9][0-9]*)\2", shown)
        if not match:
            continue
        path = match[1].decode()
        if path not in paths:
            continue
        numbered = shown[match.start(3):]
        index.setdefault(numbered, [])
        labels[shown] = (path, match[3], numbered, len(shown) - match.end())
    return labels


def _check_numbering(displayed, rows):
    # A sliced, then renumbered cat block can accidentally match isolated lines
    # at the start of the file. Require one consistent run at the stated positions.
    i = 0
    while i < len(displayed):
        start = i
        if not displayed[i].startswith(b"     1\t"):
            i += 1
            continue
        candidates = None
        while i < len(displayed):
            number = i - start + 1
            line = displayed[i]
            if not line.startswith(f"{number:6}\t".encode()):
                break
            hits = rows[i]
            paths = {path for path, n, _, _ in hits if n == number} if len(hits) <= 64 else set()
            candidates = paths if candidates is None else candidates & paths
            i += 1
        if not candidates:
            for j in range(start, i):
                rows[j] = []


def _match(workspace, paths, output):
    # Split on LF only. Every original byte, including CR and trailing space,
    # must appear in the model input. Generate display labels from archive positions.
    displayed = list(BytesIO(output))
    index = {line: [] for line in displayed}
    labels = _grep_labels(index, paths)
    # Multiple files can share one output. A labelled boundary may touch an
    # unterminated final line. Require its entire EOF text, never a free prefix.
    endings = {}
    for shown in index:
        if shown.endswith(b"\n") and not shown.endswith(b"\r\n"):
            endings.setdefault(shown[:-1], []).append(shown)
        if marker := re.search(rb"=== [^=\n]+ ===\n$", shown):
            endings.setdefault(shown[: marker.start()], []).append(shown)
    remaining = 8 * MAX_CAPTURE_BYTES
    for path in paths:
        row = workspace.files.get(path)
        if not row:
            return []
        raw = row.outputs[0]
        remaining -= raw.captured_bytes
        file = workspace.root / path
        if (
            remaining < 0
            or raw.captured_bytes > MAX_CAPTURE_BYTES
            or not raw.capture_complete
            or raw.truncated
            or file.is_symlink()
            or file.parent.is_symlink()
        ):
            return []
        data = file.read_bytes()
        if sha256(data).hexdigest() != raw.digest:
            return []
        left = 0
        for number, line in enumerate(BytesIO(data), 1):
            right = left + len(line)
            for prefix in (
                b"",
                f"{number:6}\t".encode(),
                f"{number}:".encode(),
                f"{number}-".encode(),
            ):
                rendered = prefix + line
                for key in (rendered, *endings.get(rendered, ())):
                    hits = index.get(key)
                    if hits is not None and len(hits) < 65:
                        hits.append((path, number, left, right))
            left = right

    for shown, (path, number, numbered, size) in labels.items():
        # A filename cannot break ties or override a literal match.
        hits = index[numbered]
        if len(hits) != 1:
            continue
        source, n, left, right = hits[0]
        if source == path and str(n).encode() == number and right - left == size:
            index[shown] = [] if index[shown] else hits
    rows = [index[line] for line in displayed]
    _check_numbering(displayed, rows)

    # A shared header is attributable only when adjacent lines disambiguate
    # the contiguous block. Never break ties using device order or a requested ID.
    matches = []
    cursor = 0
    while cursor < len(displayed):
        starts = rows[cursor]
        cursor += 1
        if not starts or len(starts) > 64:
            continue
        runs = {(path, n): (n, left, right) for path, n, left, right in starts}
        while cursor < len(displayed):
            next_rows = rows[cursor]
            if len(next_rows) > 64:
                break
            continued = {}
            for path, n, _left, right in next_rows:
                prior = runs.get((path, n - 1))
                if prior:
                    continued[path, n] = (prior[0], prior[1], right)
            if not continued:
                break
            runs = continued
            cursor += 1
        if len(runs) == 1:
            (path, last), (first, left, right) = next(iter(runs.items()))
            if len(matches) >= 64:
                return []
            matches.append((path, first, last, left, right))
    return matches


def _labelled_records(output, entries):
    """Accept entire ID-delimited blocks, never a substring or a guessed source."""
    parts = re.split(rb"(?m)^===== (E[1-9][0-9]*)(?=[ \n])", output)
    if len(parts) == 1:
        return set()
    counts = Counter(row["text"] for row in entries.values())
    records = set()
    for label, block in zip(parts[1::2], parts[2::2], strict=True):
        ref = label.decode()
        entry = entries.get(ref)
        if not entry or not entry["text"] or counts[entry["text"]] != 1:
            continue
        raw = entry["text"].encode()
        # Python print(label); print(text), or print(label, text); print().
        header = f" {entry['device']} {entry['path']} None\n".encode()
        if block in (b"\n" + raw + b"\n", b" " + raw + b"\n\n", header + raw + b"\n"):
            records.add(ref)
    return records


def _evidence_windows(workspace, tx, output, digest):
    data = (workspace.base / "evidence/evidence.json").read_bytes()
    if sha256(data).hexdigest() != digest:
        return []
    doc = json.loads(data)
    if doc["snapshot_id"] != workspace.version:
        return []
    shown = {line.removesuffix(b",") for line in output.split(b"\n")}
    labelled = _labelled_records(output, doc["evidence"])
    records = []
    plain = []
    for ref, entry in doc["evidence"].items():
        if not entry["text"]:
            continue
        if ref in labelled or evidence_line(ref, entry).encode() in shown:
            records.append(ref)
        # jq -r appends one newline. Never strip whitespace from the original.
        raw = entry["text"].encode()
        if output in (raw, raw + b"\n"):
            plain.append(ref)
    if not records and len(plain) == 1:
        records = plain
    windows = []
    for ref in records:
        body = evidence_body(tx, workspace.case_id, ref)
        entry = doc["evidence"][ref]
        if body and all(entry[k] == body[k] for k in (
            "evidence_id", "observation_id", "device", "command", "stream", "line_range", "text"
        )):
            windows.append(body)
    return windows


def bash_windows(workspace, tx, result, facts):
    """Called only after exact tool-result acknowledgement in a paired SDK request."""
    if (
        result.get("status") != "COMPLETED"
        or result["exit_code"] != 0
        or result["truncated"]
        or result["timed_out"]
        or not result["output"]
        or facts.get("stderr") != sha256(b"").hexdigest()
    ):
        return []
    output = result["output"].encode()
    if sha256(output).hexdigest() != facts.get("stdout"):
        return []
    paths = facts.get("accessed")
    if not isinstance(paths, list) or not 1 <= len(paths) <= 64:
        return []
    workspace.sync(tx)
    snapshot = result["snapshot_id"]
    if not snapshot or snapshot != workspace.version:
        return []
    try:
        windows = []
        marker = "/workspace/evidence/evidence.json"
        if marker in paths:
            windows = _evidence_windows(workspace, tx, output, facts.get("evidence_digest"))
            paths = [path for path in paths if path != marker]
        matches = _match(workspace, paths, output) if paths else []
        if not matches:
            return windows
        captures = {}
        with tx.savepoint():
            for path, first, last, left, right in matches:
                if path not in captures:
                    oid = workspace.resolve(tx, path, snapshot, [(first, last)])
                    raw = workspace.files[path].outputs[0]
                    archive = tx.raw_outputs(workspace.case_id).read_capture(
                        raw.digest, raw.captured_bytes, account=lambda _: None
                    )
                    captures[path] = oid, archive
                oid, archive = captures[path]
                text = archive[left:right]
                windows.append(
                    dict(
                        observation_id=oid,
                        start_byte=left,
                        end_byte=right,
                        material_ref=window_ref(oid, left, right),
                        text=text.decode(),
                    )
                )
        return windows
    except (OSError, ValueError, RawOutputError):
        # Normal evidence admission will request missing originals if needed.
        return []
