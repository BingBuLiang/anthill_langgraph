"""Match acknowledged SDK output to original bytes. No command or shell syntax input."""

import re
from hashlib import sha256
from io import BytesIO

from anthill.evidence.anchors import window_ref
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, RawOutputError


def _match(workspace, paths, output):
    # Split on LF only. Every original byte, including CR and trailing space,
    # must appear in the model input. Generate display labels from archive positions.
    displayed = list(BytesIO(output))
    index = {line: [] for line in displayed}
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

    # A shared header is attributable only when adjacent lines disambiguate
    # the contiguous block. Never break ties using device order or a requested ID.
    matches = []
    cursor = 0
    while cursor < len(displayed):
        starts = index[displayed[cursor]]
        cursor += 1
        if not starts or len(starts) > 64:
            continue
        runs = {(path, n): (n, left, right) for path, n, left, right in starts}
        while cursor < len(displayed):
            next_rows = index[displayed[cursor]]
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
        matches = _match(workspace, paths, output)
        if not matches:
            return []
        windows = []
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
