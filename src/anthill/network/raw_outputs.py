"""Case-local raw bytes. Authority to use a blob comes from its committed Observation."""

import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from anthill.contracts.errors import ContractViolation
from anthill.evidence.observation_records import RawOutputRef

MAX_CAPTURE_BYTES = 1_048_576
MAX_WINDOW_BYTES = 4096
_SHA256 = re.compile(r"[0-9a-f]{64}")


class RawOutputError(ContractViolation):
    """Unavailable, corrupt or otherwise unsafe raw material."""


@dataclass(frozen=True, slots=True)
class RawOutputWindow:
    start_byte: int
    data: bytes
    scanned_bytes: int
    start_line: int | None = None
    observation_id: str | None = None
    ref: RawOutputRef | None = None

    @property
    def end_byte(self) -> int:
        return self.start_byte + len(self.data)

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


@dataclass(frozen=True, slots=True)
class RawSearchPage:
    scanned_until: int
    next_offset: int | None
    windows: tuple[tuple[int, RawOutputWindow], ...]
    match_lines: tuple[int, ...] = ()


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

    def _request_db(self) -> sqlite3.Connection:
        # Keep this index beside, but independent from, existing content blobs.
        try:
            with self._base(create=True):
                pass
            path = self._root / self._case / "requests.sqlite3"
            if path.is_symlink():
                raise RawOutputError("REQUEST_STORE_UNSAFE")
            db = sqlite3.connect(path, timeout=10)
            os.chmod(path, 0o600)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS requests "
                "(request_id TEXT PRIMARY KEY, request TEXT NOT NULL, observation TEXT)"
            )
            db.commit()
            return db
        except (OSError, sqlite3.Error) as exc:
            raise RawOutputError("REQUEST_STORE_UNAVAILABLE") from exc

    def reserve_request(self, request_id: str, request: str) -> tuple[bool, str | None]:
        """Reserve once, or return the durable result; incomplete reservations fail closed."""
        try:
            with closing(self._request_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT request, observation FROM requests WHERE request_id=?", (request_id,)
                ).fetchone()
                if row is None:
                    db.execute("INSERT INTO requests VALUES (?, ?, NULL)", (request_id, request))
                    return True, None
                if row[0] != request:
                    raise ContractViolation(f"conflicting request ID: {request_id}")
                return False, row[1]
        except sqlite3.Error as exc:
            raise RawOutputError("REQUEST_STORE_UNAVAILABLE") from exc

    def complete_request(self, request_id: str, request: str, observation: str) -> None:
        try:
            with closing(self._request_db()) as db, db:
                cursor = db.execute(
                    "UPDATE requests SET observation=? "
                    "WHERE request_id=? AND request=? AND observation IS NULL",
                    (observation, request_id, request),
                )
                if cursor.rowcount != 1:
                    raise RawOutputError("REQUEST_RESERVATION_LOST")
        except sqlite3.Error as exc:
            raise RawOutputError("REQUEST_STORE_UNAVAILABLE") from exc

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
    def _publish(blob_dir: int, digest: str, data: bytes) -> None:
        temp = f".{uuid4().hex}.tmp"
        fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=blob_dir)
        try:
            with os.fdopen(fd, "w+b") as stream:
                stream.write(data)
                stream.flush()
                stream.seek(0)
                captured = stream.read(len(data) + 1)
                if len(captured) != len(data) or sha256(captured).hexdigest() != digest:
                    raise RawOutputError("RAW_OUTPUT_STAGING_MISMATCH")
                os.fsync(stream.fileno())
            os.link(temp, digest, src_dir_fd=blob_dir, dst_dir_fd=blob_dir)
        finally:
            os.unlink(temp, dir_fd=blob_dir)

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

    def assert_archived(self, digest: str, size: int) -> None:
        r"""确认某条 `RawOutputRef` 指向的归档**确实存在且大小相符**。

        用途（SDO-P0.4 / 审计 R-07）：`ObservationRecord` 声明
        `raw_archive_status="AVAILABLE"` 意味着“这条原始回显已经归档”。但
        "声明"与"事实"之间原先是没有任何校验的：任何能调用
        `append_observation()` 的代码都可以写一条指向不存在摘要的记录，之后
        `EvidenceAccess` 只能靠下游读盘失败才发现。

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
        elif kind == "config_block":
            lines = data.splitlines(keepends=True)
            offsets: list[int] = []
            pos = 0
            for line in lines:
                offsets.append(pos)
                pos += len(line)
            index = next(i for i, start in enumerate(offsets) if start <= anchor < start + len(lines[i]))
            def is_header(line: bytes) -> bool:
                stripped = line.strip()
                return bool(stripped) and not line.startswith((b" ", b"\t")) and stripped not in (b"!", b"#", b"end", b"exit")
            while index >= 0 and not is_header(lines[index]):
                if lines[index].strip() in (b"!", b"#", b"end", b"exit"):
                    raise RawOutputError("RAW_OUTPUT_STRUCTURE_NOT_FOUND")
                index -= 1
            if index < 0:
                raise RawOutputError("RAW_OUTPUT_STRUCTURE_NOT_FOUND")
            start = offsets[index]
            stop = index + 1
            while stop < len(lines) and not is_header(lines[stop]) and lines[stop].strip() not in (b"!", b"#", b"end", b"exit"):
                stop += 1
            end = offsets[stop] if stop < len(lines) else size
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
        account: Callable[[int], None] | None = None,
    ) -> RawOutputWindow:
        if any(type(value) is not int for value in (start, end, size)) or not (
            0 <= start <= end <= size and end - start <= MAX_WINDOW_BYTES
        ):
            raise RawOutputError("RAW_OUTPUT_INVALID_RANGE")
        data = self._verified(digest, size, account)
        return RawOutputWindow(start, data[start:end], len(data))

    def read_lines(
        self, digest: str, size: int, line: int, *, before: int = 0, after: int = 0,
        account: Callable[[int], None] | None = None,
    ) -> RawOutputWindow:
        """Return a window of LF-delimited lines with 1-based line numbers."""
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
    def _line_window(data: bytes, line: int, before: int, after: int) -> RawOutputWindow:
        size = len(data)
        first = max(1, line - before)
        start = center = 0
        for current in range(1, line):
            newline = data.find(b"\n", center)
            if newline < 0 or newline + 1 == size:
                raise RawOutputError("RAW_OUTPUT_LINE_MISSING")
            center = newline + 1
            if current + 1 == first:
                start = center
        if size == 0:
            raise RawOutputError("RAW_OUTPUT_LINE_MISSING")
        end = center
        for _ in range(after + 1):
            newline = data.find(b"\n", end)
            end = size if newline < 0 else newline + 1
            if end == size:
                break
        # Prefer the requested line when preceding context alone would fill the window.
        if center - start >= MAX_WINDOW_BYTES:
            start, first = center, line
        return RawOutputWindow(start, data[start:min(end, start + MAX_WINDOW_BYTES)], size, first)

    def search(
        self, digest: str, size: int, needle: bytes, start: int, end: int, *,
        account: Callable[[int], None] | None = None,
    ) -> RawSearchPage:
        if not 0 <= start <= end <= size or not 0 < len(needle) <= 256:
            raise RawOutputError("RAW_OUTPUT_INVALID_SEARCH")
        data = self._verified(digest, size, account)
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
            scanned, cursor if cursor < end else None, tuple(windows), tuple(match_lines),
        )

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
