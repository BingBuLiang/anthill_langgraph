"""Case-local raw bytes. Authority to use a blob comes from its committed Observation."""

from __future__ import annotations

import json
import os
import re
import stat
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import RLock
from uuid import uuid4

from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import RawOutputWindow

MAX_CAPTURE_BYTES = 1_048_576
MAX_WINDOW_BYTES = 8192
OBSERVATION_WINDOW_BYTES = 32 * 1024
_SHA256 = re.compile(r"[0-9a-f]{64}")
# Bounded process-local cache; every hit is tied to an opened, checked index file.
_INDEX_CACHE: OrderedDict[tuple, tuple[int, ...]] = OrderedDict()
_INDEX_CACHE_LOCK = RLock()


def _window_end(data: bytes, start: int, limit: int, window_bytes: int) -> int:
    """Bound a page without splitting a UTF-8 character at the byte limit."""
    end = min(start + window_bytes, limit)
    while start < end < limit and data[end] & 0xC0 == 0x80:
        end -= 1
    return end


class RawOutputError(ContractViolation):
    """Unavailable, corrupt or otherwise unsafe raw material."""


class MissingLine(RawOutputError):
    def __init__(self, line_count):
        super().__init__("RAW_OUTPUT_LINE_MISSING")
        self.line_count = line_count


@contextmanager
def _directory(
    name: str | Path, *, parent: int | None = None, create: bool = False,
) -> Iterator[int]:
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if parent is not None and os.fstat(fd).st_mode & 0o077:
            raise RawOutputError("RAW_OUTPUT_UNSAFE_DIRECTORY")
        if create and parent is not None:
            os.fsync(parent)
        yield fd
    finally:
        os.close(fd)


class RawOutputStore:
    def __init__(self, root: Path, case_id: str, *, persistent: bool = True) -> None:
        self.persistent = persistent
        self.case_id = case_id
        self._root = root
        self._case = sha256(case_id.encode()).hexdigest()

    @contextmanager
    def _base(self, *, create: bool = False) -> Iterator[int]:
        with (
            _directory(self._root.parent) as parent,
            _directory(self._root.name, parent=parent, create=create) as root,
            _directory(self._case, parent=root, create=create) as case,
            _directory("sha256", parent=case, create=create) as base,
        ):
            yield base

    def case_directory(self) -> Path:
        """Ensure the private Case directory exists before opening a sibling index."""
        with self._base(create=True):
            return self._root / self._case

    @staticmethod
    def _read(
        blob_dir: int, digest: str, size: int, account: Callable[[int], None] | None = None,
    ) -> bytes:
        fd = os.open(digest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=blob_dir)
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise RawOutputError("RAW_OUTPUT_UNSAFE_FILE")
            if metadata.st_size != size:
                raise RawOutputError("RAW_OUTPUT_SIZE_MISMATCH")
            data = stream.read(size)
            final_size = os.fstat(stream.fileno()).st_size
        if account is not None:
            account(len(data))
        if final_size != size or len(data) != size or sha256(data).hexdigest() != digest:
            raise RawOutputError("RAW_OUTPUT_DIGEST_MISMATCH")
        return data

    @staticmethod
    def _publish(blob_dir: int, digest: str, data: bytes, *, content_digest: str | None = None) -> None:
        temp = f".{uuid4().hex}.tmp"
        fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=blob_dir)
        try:
            with os.fdopen(fd, "w+b") as stream:
                stream.write(data)
                stream.flush()
                stream.seek(0)
                captured = stream.read(len(data) + 1)
                if len(captured) != len(data) or sha256(captured).hexdigest() != (content_digest or digest):
                    raise RawOutputError("RAW_OUTPUT_STAGING_MISMATCH")
                os.fsync(stream.fileno())
            os.link(temp, digest, src_dir_fd=blob_dir, dst_dir_fd=blob_dir)
        finally:
            os.unlink(temp, dir_fd=blob_dir)

    @staticmethod
    def _index(data: bytes) -> bytes:
        digest = sha256(data).hexdigest()
        offsets = [0]
        offsets.extend(i + 1 for i, byte in enumerate(data) if byte == 10 and i + 1 < len(data))
        if data:
            offsets.append(len(data))
        payload = json.dumps([1, digest, len(data), offsets], separators=(",", ":")).encode()
        return sha256(payload).hexdigest().encode() + b"\n" + payload

    @staticmethod
    def index_digest(data: bytes) -> str:
        """Digest of the canonical standalone line index for these exact bytes."""
        return sha256(RawOutputStore._index(data)).hexdigest()

    def put(self, data: bytes) -> str:
        digest = sha256(data).hexdigest()
        try:
            with self._base(create=True) as base, _directory(
                digest[:2], parent=base, create=True,
            ) as blob_dir:
                try:
                    self._read(blob_dir, digest, len(data))
                except FileNotFoundError:
                    try:
                        self._publish(blob_dir, digest, data)
                    except FileExistsError:
                        # A concurrent publisher won. Verify the bytes through one descriptor.
                        pass
                    self._read(blob_dir, digest, len(data))
                index = self._index(data)
                name = digest + ".lines"
                try:
                    self._publish(blob_dir, name, index, content_digest=sha256(index).hexdigest())
                except FileExistsError:
                    # Existing or concurrently published indexes must match exactly.
                    pass
                if self._read_index_file(blob_dir, name) != index:
                    raise RawOutputError("RAW_OUTPUT_INDEX_INTEGRITY")
                os.fsync(blob_dir)
        except OSError as exc:
            raise RawOutputError("RAW_OUTPUT_WRITE_FAILED") from exc
        return digest

    def _verified(
        self, digest: str, size: int, account: Callable[[int], None] | None = None,
    ) -> bytes:
        if (
            not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            or type(size) is not int or size < 0
        ):
            raise RawOutputError("RAW_OUTPUT_INVALID_REFERENCE")
        try:
            with self._base() as base, _directory(digest[:2], parent=base) as blob_dir:
                return self._read(blob_dir, digest, size, account)
        except FileNotFoundError as exc:
            raise RawOutputError("RAW_OUTPUT_MISSING") from exc
        except OSError as exc:
            raise RawOutputError("RAW_OUTPUT_READ_FAILED") from exc

    def verify(self, digest: str, size: int) -> None:
        """Authenticate a saved receipt before replay, including zero-length captures."""
        self._verified(digest, size)

    def assert_archived(self, digest: str, size: int) -> None:
        r"""确认某条 `RawOutputRef` 指向的归档**确实存在且大小相符**。

        用途（SDO-P0.4 / 审计 R-07）：`ObservationRecord` 声明
        `raw_archive_status="AVAILABLE"` 意味着“这条原始回显已经归档”。但
        "声明"与"事实"之间原先是没有任何校验的：任何能调用
        `append_observation()` 的代码都可以写一条指向不存在摘要的记录，之后
        归档读取方只能在读盘失败时发现。

        本方法只做**廉价的可用性核对**（存在性 + 大小 + 文件属性），**不重算摘要**：
        重算会在每次事务提交时把整份回显再读一遍，属于 I/O 放大。摘要一致性由
        读取路径 `_verified()` 在真正消费内容时重算，两者分工不同：
        这里防"记录指向不存在的归档"，那里防"归档内容被改写"。

        Args:
            digest: 期望的 SHA-256 摘要（小写十六进制）。
            size: 期望的归档字节数。

        Raises:
            RawOutputError: 引用形状非法、归档缺失、大小不符或文件属性不安全。
        """
        self.archive_stamp(digest, size)

    def archive_stamp(self, digest: str, size: int) -> tuple[int, ...]:
        """Identify an unchanged archive file after checking the same safe path and metadata."""
        if (
            not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            or type(size) is not int or size < 0
        ):
            raise RawOutputError("OBSERVATION_ARCHIVE_INVALID_REF")
        try:
            with self._base() as base, _directory(digest[:2], parent=base) as blob_dir:
                fd = os.open(digest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=blob_dir)
                with os.fdopen(fd, "rb") as stream:
                    metadata = os.fstat(stream.fileno())
        except FileNotFoundError as exc:
            raise RawOutputError("OBSERVATION_ARCHIVE_MISSING") from exc
        except OSError as exc:
            raise RawOutputError("OBSERVATION_ARCHIVE_UNREADABLE") from exc
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise RawOutputError("OBSERVATION_ARCHIVE_UNSAFE_FILE")
        if metadata.st_size != size:
            raise RawOutputError("OBSERVATION_ARCHIVE_SIZE_MISMATCH")
        return (metadata.st_dev, metadata.st_ino, metadata.st_size,
                metadata.st_mtime_ns, metadata.st_ctime_ns)

    def structure_range(
        self, digest: str, size: int, kind: str, anchor: int, *,
        account: Callable[[int], None] | None = None,
    ) -> tuple[bytes, int, int]:
        """Resolve a contiguous source range after verifying the whole archived blob."""
        if type(anchor) is not int or not 0 <= anchor < size:
            raise RawOutputError("RAW_OUTPUT_STRUCTURE_ANCHOR_INVALID")
        data = self._verified(digest, size, account)
        if kind == "json_object":
            try:
                text = data.decode("utf-8")
                json.loads(text, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise RawOutputError("RAW_OUTPUT_JSON_INVALID") from exc
            stack: list[tuple[int, int]] = []
            objects: list[tuple[int, int]] = []
            in_string = escaped = False
            for pos, byte in enumerate(data):
                if in_string:
                    if escaped:
                        escaped = False
                    elif byte == 92:
                        escaped = True
                    elif byte == 34:
                        in_string = False
                elif byte == 34:
                    in_string = True
                elif byte in (123, 91):
                    stack.append((byte, pos))
                elif byte in (125, 93):
                    opening, start = stack.pop()
                    if opening == 123 and start <= anchor < pos + 1:
                        objects.append((start, pos + 1))
            if not objects:
                raise RawOutputError("RAW_OUTPUT_STRUCTURE_NOT_FOUND")
            start, end = min(objects, key=lambda item: item[1] - item[0])
        else:
            raise RawOutputError("RAW_OUTPUT_STRUCTURE_KIND_INVALID")
        return data, start, end

    def read_capture(
        self, digest: str, size: int, *, account: Callable[[int], None],
    ) -> bytes:
        """Read a bounded, digest-verified capture for trusted parsing."""
        if not 0 < size <= MAX_CAPTURE_BYTES:
            raise RawOutputError("RAW_OUTPUT_INVALID_RANGE")
        return self._verified(digest, size, account)

    def read_range(
        self, digest: str, size: int, start: int, end: int, *,
        observation_window: bool = False,
        account: Callable[[int], None] | None = None,
    ) -> RawOutputWindow:
        window_bytes = OBSERVATION_WINDOW_BYTES if observation_window else MAX_WINDOW_BYTES
        if any(type(value) is not int for value in (start, end, size)) or not (
            0 <= start <= end <= size and end - start <= window_bytes
        ):
            raise RawOutputError("RAW_OUTPUT_INVALID_RANGE")
        data = self._verified(digest, size, account)
        # Keep explicit byte selections exact. Only a full page needs a successor.
        page_end = _window_end(data, start, size, window_bytes)
        following = None
        if end < size and end >= page_end:
            # Both CLI and archive pages are continued via read_observation.
            following = _window_end(data, page_end, size, OBSERVATION_WINDOW_BYTES)
        return RawOutputWindow(start, data[start:end], size, data.count(b"\n", 0, start) + 1,
                               next_window_end_byte=following)

    @staticmethod
    def _read_index_file(blob_dir: int, name: str) -> bytes:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=blob_dir)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 20_000_000:
                raise RawOutputError("RAW_OUTPUT_INDEX_INTEGRITY")
            data = stream.read(info.st_size + 1)
            if len(data) != info.st_size:
                raise RawOutputError("RAW_OUTPUT_INDEX_INTEGRITY")
            return data

    def verify_index(self, digest: str, size: int, total_lines: int, index_digest: str) -> None:
        """Bind a reference to the canonical index of the verified archive at commit."""
        data = self._verified(digest, size)
        index = self._index(data)
        count = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
        if (type(total_lines) is not int or total_lines != count
                or index_digest != sha256(index).hexdigest()):
            raise RawOutputError("RAW_OUTPUT_INDEX_INTEGRITY")
        try:
            with self._base() as base, _directory(digest[:2], parent=base) as blob_dir:
                if self._read_index_file(blob_dir, digest + ".lines") != index:
                    raise RawOutputError("RAW_OUTPUT_INDEX_INTEGRITY")
        except OSError as exc:
            raise RawOutputError("RAW_OUTPUT_INDEX_INTEGRITY") from exc

    def line_range(
        self, digest: str, size: int, first_line: int, last_line: int, *,
        index_digest: str, total_lines: int,
        account: Callable[[int], None] | None = None,
    ) -> tuple[int, int]:
        """Resolve inclusive 1-based LF-delimited lines to a half-open byte range.

        Line terminators, including CRLF, are included in the selected bytes.
        Like other store reads, callers must first authorize the archive reference.
        """
        if (type(first_line) is not int or type(last_line) is not int
                or first_line < 1 or last_line < first_line):
            raise RawOutputError("RAW_OUTPUT_INVALID_LINE")
        offsets = self._offsets(digest, size, total_lines, index_digest)
        if last_line > total_lines:
            raise MissingLine(total_lines)
        return offsets[first_line - 1], offsets[last_line]

    def window_lines(self, raw, start, end):
        """Translate a confirmed byte slice into public line numbers, including partial lines."""
        offsets = self._offsets(raw.digest, raw.captured_bytes, raw.total_lines, raw.index_digest)
        if not 0 <= start < end <= raw.captured_bytes:
            raise RawOutputError("RAW_OUTPUT_INVALID_RANGE")
        first, last = bisect_right(offsets, start), bisect_right(offsets, end - 1)
        return first, last, (offsets[first - 1], offsets[last]) != (start, end)

    def _offsets(self, digest, size, total_lines, index_digest):
        if (not isinstance(digest, str) or not _SHA256.fullmatch(digest)
                or not isinstance(index_digest, str) or not _SHA256.fullmatch(index_digest)
                or type(size) is not int or size < 0
                or type(total_lines) is not int or total_lines < 0):
            raise RawOutputError("RAW_OUTPUT_INVALID_REFERENCE")
        try:
            self.archive_stamp(digest, size)
            with self._base() as base, _directory(digest[:2], parent=base) as blob_dir:
                fd = os.open(digest + ".lines", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=blob_dir)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 20_000_000:
                        raise ValueError
                    stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    key = (str(self._root), self._case, digest, size, total_lines, index_digest, stamp)
                    with _INDEX_CACHE_LOCK:
                        offsets = _INDEX_CACHE.get(key)
                        if offsets is not None:
                            _INDEX_CACHE.move_to_end(key)
                    if offsets is None:
                        encoded = stream.read(info.st_size + 1)
                        after = os.fstat(stream.fileno())
                        if (len(encoded) != info.st_size or
                                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != stamp
                                or sha256(encoded).hexdigest() != index_digest):
                            raise ValueError
                        checksum, payload = encoded.split(b"\n", 1)
                        if checksum != sha256(payload).hexdigest().encode():
                            raise ValueError
                        version, bound_digest, bound_size, values = json.loads(payload)
                        if (type(version) is not int or version != 1 or bound_digest != digest
                                or type(bound_size) is not int or bound_size != size
                                or not isinstance(values, list) or len(values) != total_lines + 1
                                or not values or values[0] != 0
                                or any(type(n) is not int for n in values)
                                or any(a >= b for a, b in zip(values, values[1:]))
                                or values[-1] != size or (size == 0 and values != [0])):
                            raise ValueError
                        offsets = tuple(values)
                        with _INDEX_CACHE_LOCK:
                            _INDEX_CACHE[key] = offsets
                            _INDEX_CACHE.move_to_end(key)
                            while len(_INDEX_CACHE) > 32:
                                _INDEX_CACHE.popitem(last=False)
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise RawOutputError("RAW_OUTPUT_INDEX_INTEGRITY") from exc
        return offsets

    def read_lines(
        self, digest: str, size: int, line: int, *, before: int = 0, after: int = 0,
        observation_window: bool = False,
        account: Callable[[int], None] | None = None,
    ) -> RawOutputWindow:
        """Return a window of LF-delimited lines with 1-based line numbers."""
        if observation_window:
            if (type(line) is not int or line < 1 or type(after) is not int or after < 0
                    or type(before) is not int or before != 0):
                raise RawOutputError("RAW_OUTPUT_INVALID_LINE")
            data = self._verified(digest, size, account)
            return self._line_window(data, line, 0, after, OBSERVATION_WINDOW_BYTES)
        return self.read_line_windows(
            digest, size, line, ((before, after),), account=account,
        )[0]

    def read_line_windows(
        self, digest: str, size: int, line: int, contexts: tuple[tuple[int, int], ...],
        *, account: Callable[[int], None] | None = None,
    ) -> tuple[RawOutputWindow, ...]:
        """Project several contexts around one line from a single verified archive scan."""
        if type(line) is not int or line < 1 or any(
            type(before) is not int or type(after) is not int
            or not (0 <= before <= 100 and 0 <= after <= 100)
            for before, after in contexts
        ):
            raise RawOutputError("RAW_OUTPUT_INVALID_LINE")
        data = self._verified(digest, size, account)
        return tuple(self._line_window(data, line, before, after) for before, after in contexts)

    @staticmethod
    def _line_window(data: bytes, line: int, before: int, after: int,
                     window_bytes: int = MAX_WINDOW_BYTES) -> RawOutputWindow:
        size = len(data)
        first = max(1, line - before)
        start = center = 0
        for current in range(1, line):
            newline = data.find(b"\n", center)
            if newline < 0 or newline + 1 == size:
                raise MissingLine(current if size else 0)
            center = newline + 1
            if current + 1 == first:
                start = center
        if size == 0:
            raise MissingLine(0)
        end = center
        for _ in range(after + 1):
            newline = data.find(b"\n", end)
            end = size if newline < 0 else newline + 1
            if end == size:
                break
        # Prefer the requested line when preceding context alone would fill the window.
        if center - start >= window_bytes:
            start, first = center, line
        stop = min(end, start + window_bytes)
        page_end = _window_end(data, start, end, window_bytes)
        following = _window_end(data, page_end, end, window_bytes) if page_end < end else None
        return RawOutputWindow(start, data[start:stop], size, first,
                               selection_end_byte=end, next_window_end_byte=following)

    def search(
        self, digest: str, size: int, needle: bytes, start: int, end: int, *,
        account: Callable[[int], None] | None = None,
    ) -> RawSearchPage:
        if not 0 <= start <= end <= size or not 0 < len(needle) <= 256:
            raise RawOutputError("RAW_OUTPUT_INVALID_SEARCH")
        data = self._verified(digest, size, account)

        return search_page(data, needle, start, end)

    def digests(self) -> frozenset[str]:
        """Read-only inventory for orphan auditing. Ignores staging files."""
        try:
            with self._base() as base:
                found: set[str] = set()
                for shard in os.listdir(base):
                    if not re.fullmatch(r"[0-9a-f]{2}", shard):
                        continue
                    with _directory(shard, parent=base) as blob_dir:
                        found.update(
                            name for name in os.listdir(blob_dir)
                            if name.startswith(shard) and _SHA256.fullmatch(name)
                        )
                return frozenset(found)
        except FileNotFoundError:
            return frozenset()
        except OSError as exc:
            raise RawOutputError("RAW_OUTPUT_INVENTORY_FAILED") from exc


@dataclass(frozen=True, slots=True)
class RawSearchPage:
    scanned_until: int
    next_offset: int | None
    windows: tuple[tuple[int, RawOutputWindow], ...]
    match_lines: tuple[int, ...] = ()


def search_page(data: bytes, needle: bytes, start: int, end: int) -> RawSearchPage:
    size = len(data)
    if not needle or not 0 <= start <= end <= size:
        raise ValueError("invalid search bounds")
    limit = min(start + 65_536, end)
    overlap = min(end, limit + len(needle) - 1)
    windows = []
    match_lines = []
    cursor = start
    while len(windows) < 10:
        match = data.find(needle, cursor, overlap)
        if match < 0 or match >= limit:
            cursor = limit
            break
        left = data.rfind(b"\n", max(0, match - 64), match) + 1
        left = max(left, match - 64)
        right = match + len(needle)
        newline = data.find(b"\n", right, min(size, right + 64))
        right = newline + 1 if newline >= 0 else min(size, right + 64)
        windows.append((match, RawOutputWindow(left, data[left:right], size)))
        match_lines.append(data.count(b"\n", 0, match) + 1)
        cursor = match + 1
    scanned = min(overlap, cursor + len(needle) - 1)
    return RawSearchPage(
        scanned,
        cursor if cursor < end else None,
        tuple(windows),
        tuple(match_lines),
    )


def check_archive_identity(case_id, observation):
    if (
        observation.case_id != case_id
        or observation.status != "SUCCEEDED"
        or not observation.outputs
    ):
        raise RawOutputError("RAW_OUTPUT_UNAVAILABLE")
