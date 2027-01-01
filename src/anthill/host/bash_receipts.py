"""Recognize lossless Bash displays only. Never execute or rewrite a command."""

import re
from hashlib import sha256

from anthill.evidence.anchors import window_ref
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, RawOutputError

_DEVICE = r"[A-Za-z0-9_.-]+"
_PATH = rf"(?:/workspace/observations/|\./)?({_DEVICE}/[A-Za-z0-9_.-]+\.txt)"
_CAT = re.compile(rf"cat( -n)? {_PATH}(?: *\| *sed -n '([0-9]{{1,8}}),([0-9]{{1,8}})p')?")
_SED = re.compile(rf"sed -n '([0-9]{{1,8}}),([0-9]{{1,8}})p' {_PATH}")
_GREP = re.compile(
    rf"""grep -(?:n|nF|Fn) (?:'[^'\n]*'|"[A-Za-z0-9_ .:/-]+"|[A-Za-z0-9_./:]+) {_PATH}"""
)
_LOOP = re.compile(rf"for d in ({_DEVICE}(?: {_DEVICE})*); do (.+); done")
_LABEL = re.compile(r'echo "([A-Za-z0-9_ .:=()/-]+)"')


def _displays(command):
    """Only literal reads and labelled batches. Unsupported syntax earns no receipt."""
    loop = _LOOP.fullmatch(command)
    if loop:
        devices = loop[1].split()
        if len(devices) > 64 or len(devices) * len(loop[2]) > 65536:
            return
        command = "; ".join(
            loop[2].replace("$d/", d + "/").replace("$d ", d + " ") for d in devices
        )
    for part in command.split("; "):
        if part == "echo":
            yield b"\n"
        elif label := _LABEL.fullmatch(part):
            yield (label[1] + "\n").encode()
        elif sed := _SED.fullmatch(part):
            yield (None, sed[3], sed[1], sed[2])
        elif cat := _CAT.fullmatch(part):
            yield cat.groups()
        else:
            yield None


def _match(workspace, command, output):
    offset = 0
    matches = []
    command = command.strip().removeprefix("cd /workspace/observations; ")
    grep = _GREP.fullmatch(command)
    displays = [(None, grep[1], None, None)] if grep else _displays(command)
    for part in displays:
        if isinstance(part, bytes):
            if not output.startswith(part, offset):
                return []
            offset += len(part)
            continue
        if not part or len(matches) >= 64:
            return []
        numbered, path, first, last = part
        row = workspace.files.get(path)
        if not row:
            return []
        raw = row.outputs[0]
        if raw.captured_bytes > MAX_CAPTURE_BYTES:
            return []
        file = workspace.root / path
        if (
            file.is_symlink()
            or file.parent.is_symlink()
            or not raw.capture_complete
            or raw.truncated
        ):
            return []
        data = file.read_bytes()
        if not data or sha256(data).hexdigest() != raw.digest:
            return []
        low, high = (int(first), int(last)) if first else (1, raw.total_lines)
        if not 1 <= low <= high:
            return []
        left = right = 0
        # Split on LF only. Preserve CR, spaces, and a missing final newline.
        for number in range(1, min(high, raw.total_lines) + 1):
            end = data.find(b"\n", right)
            end = end + 1 if end >= 0 else len(data)
            if grep:
                # Never interpret the search expression. Verify only reported lines,
                # not search completeness, against their original numbered positions.
                line = f"{number}:".encode() + data[right:end]
                if output.startswith(line, offset):
                    if len(matches) >= 64:
                        return []
                    matches.append((path, number, number, right, end, data[right:end]))
                    offset += len(line)
                    if offset == len(output):
                        break
            elif number < low:
                left = end
            else:
                prefix = f"{number:6}\t".encode() if numbered else b""
                line = prefix + data[right:end]
                if not output.startswith(line, offset):
                    return []
                offset += len(line)
            right = end
        if not grep and left < right:
            matches.append((path, low, min(high, raw.total_lines), left, right, data[left:right]))
    return matches if offset == len(output) else []


def bash_windows(workspace, tx, command, result, facts):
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
    workspace.sync(tx)
    snapshot = result["snapshot_id"]
    if not snapshot or snapshot != workspace.version:
        return []
    try:
        matches = _match(workspace, command, output)
        if not matches:
            return []
        windows = []
        captures = {}
        with tx.savepoint():
            for path, first, last, left, right, text in matches:
                if path not in captures:
                    oid = workspace.resolve(tx, path, snapshot, [(first, last)])
                    raw = workspace.files[path].outputs[0]
                    archive = tx.raw_outputs(workspace.case_id).read_capture(
                        raw.digest, raw.captured_bytes, account=lambda _: None
                    )
                    captures[path] = oid, archive
                oid, archive = captures[path]
                if archive[left:right] != text:
                    raise ValueError("Unverified original")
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
