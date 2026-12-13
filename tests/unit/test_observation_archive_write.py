r"""观测写入点的归档可用性核对（SDO-P0.4 / 审计 R-07、A01-6）。

本文件的被测对象是 `DomainTransaction.append_observation()`，不是
`EvidenceAccess`、不是 `RawOutputStore` 自身。要钉住的是一个**认识隔离**性质：

    "声明某条原始回显已归档"（`raw_archive_status="AVAILABLE"`）必须对应
    "此刻磁盘上真有一份大小相符的归档"；否则写入被拒绝。

在此之前，这个声明在入库期完全不被核对：任何能调用 `append_observation()`
的代码都可以写一条指向不存在摘要的记录，污染要等到下游 `EvidenceAccess`
读盘才暴露 —— 那时"这条观测有原始输出"已经进入了权威访问路径。

**本文件同时明确边界**：入库期只做廉价核对（存在性 + 大小 + 文件属性），
**不重算摘要**。摘要一致性是消费期责任，由 `RawOutputStore._verified()`
在真正读内容时重算。`test_commit_does_not_rehash_*` 把这条边界写成可执行断言，
避免日后有人把它误读成"入库已保证内容完整"。

另需注意：**归档存在不等于写入者有权写入**。本文件只证明"声明与事实相符"，
写权限仍由装配点的显式 `ReadPermissionPolicy` 与能力白名单决定（审计 R-07：
Capability ID / Parser Version / 摘要 / 内容寻址都不能代替写权限）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.network.raw_outputs import RawOutputError

CASE_ID = "case:sdo-p0-4"
OTHER_CASE = "case:sdo-p0-4-other"


@pytest.fixture
def store(tmp_path: Path) -> SQLiteDomainStore:
    # `RawOutputStore` 要求归档根目录的父目录已存在（它自己只创建根目录）。
    (tmp_path / "cases").mkdir()
    store = SQLiteDomainStore(tmp_path / "cases" / "state.sqlite3")
    # `observations.case_id` 有外键约束，Case 行必须先存在。
    with store.transaction() as tx:
        for case_id in (CASE_ID, OTHER_CASE):
            tx.create(
                CaseRecord(
                    case_id=case_id,
                    task=TaskContract(
                        question="Destination 192.0.2.1 is unreachable from CE.",
                        goal=DiagnosisGoal.single_symptom(
                            "Destination 192.0.2.1 is unreachable from CE.",
                            object_hints=("CE",),
                        ),
                        readable_devices=frozenset({"CE"}),
                    ),
                )
            )
    return store


def archived(
    digest: str,
    size: int,
    *,
    case_id: str = CASE_ID,
    stream: str = "stdout",
    observation_id: str = "obs:archive",
    status: str = "AVAILABLE",
) -> ObservationRecord:
    """构造一条"声明已归档"的观测；`refs` 与状态位由契约自身校验。"""
    return ObservationRecord(
        observation_id=observation_id,
        request_id="request:archive",
        case_id=case_id,
        device="CE",
        operation="READ_BGP_PEER_STATUS",
        status="SUCCEEDED",
        collected_at=datetime.now(UTC),
        raw_archive_status=status,
        raw_output_refs=(
            RawOutputRef(stream=stream, digest=digest, captured_bytes=size),
        ),
    )


def unarchived(observation_id: str = "obs:no-archive") -> ObservationRecord:
    return ObservationRecord(
        observation_id=observation_id,
        request_id="request:archive",
        case_id=CASE_ID,
        device="CE",
        operation="READ_BGP_PEER_STATUS",
        status="SUCCEEDED",
        collected_at=datetime.now(UTC),
        raw_archive_status="UNAVAILABLE",
        raw_archive_error="adapter did not capture streams",
    )


def test_declared_archive_must_exist_at_commit(store: SQLiteDomainStore) -> None:
    """声明 AVAILABLE 但归档缺失 → 写入被拒，且事务整体回滚。"""
    forged = archived("b" * 64, 12)
    with pytest.raises(ContractViolation, match="OBSERVATION_ARCHIVE_MISSING"):
        with store.transaction() as tx:
            tx.append_observation(forged)

    with store.transaction(write=False) as tx:
        assert tx.observations(CASE_ID) == ()


def test_forged_capture_size_is_rejected(store: SQLiteDomainStore) -> None:
    """摘要真实但 `captured_bytes` 不符 → 拒绝。

    这是最阴险的一种伪造：`digest` 指向一个**确实存在**的归档，只是尺寸说得不对。
    若入库期不核对大小，记录会成功落库，直到留证时按错误长度切片才发现问题。
    """
    data = b"BGP peer 192.0.2.1 is Established\n"
    digest = store.raw_outputs(CASE_ID).put(data)

    with pytest.raises(ContractViolation, match="OBSERVATION_ARCHIVE_SIZE_MISMATCH"):
        with store.transaction() as tx:
            tx.append_observation(archived(digest, len(data) + 1))

    with store.transaction(write=False) as tx:
        assert tx.observations(CASE_ID) == ()

    # 尺寸正确的同一条记录才是可写入的（内容寻址的"诚实路径"）。
    with store.transaction() as tx:
        tx.append_observation(archived(digest, len(data)))
    with store.transaction(write=False) as tx:
        assert [item.observation_id for item in tx.observations(CASE_ID)] == ["obs:archive"]


def test_payload_and_archive_are_one_object_under_content_addressing(
    store: SQLiteDomainStore,
) -> None:
    """"伪造 payload + 真实 blob" 在内容寻址下必然变成"摘要不存在"。

    `RawOutputRef.digest` 是内容摘要，不是指针。因此"我声称回显是 X，但磁盘上
    存在的是 Y"在结构上只有两种结局：要么摘要算错（`OBSERVATION_ARCHIVE_MISSING`），
    要么大小不符（`..._SIZE_MISMATCH`）。没有第三种"悄悄写进去"的路径。
    """
    real = b"peer state Established\n"
    real_digest = store.raw_outputs(CASE_ID).put(real)
    forged_payload = b"peer state Idle\n"
    forged_digest = sha256(forged_payload).hexdigest()
    assert forged_digest != real_digest

    with pytest.raises(ContractViolation, match="OBSERVATION_ARCHIVE_MISSING"):
        with store.transaction() as tx:
            tx.append_observation(archived(forged_digest, len(forged_payload)))

    # 反过来：把真实摘要配上伪造内容的长度，同样不能过。
    with pytest.raises(ContractViolation, match="OBSERVATION_ARCHIVE_SIZE_MISMATCH"):
        with store.transaction() as tx:
            tx.append_observation(archived(real_digest, len(forged_payload)))


def test_declared_available_without_stream_refs_is_a_contract_error() -> None:
    """没有流引用却声明 AVAILABLE —— 契约层就拒绝，不进存储层。

    审计要求的"无 blob 引用却声明 AVAILABLE → 拒绝"在这里已经由
    `ObservationRecord._collection_window_is_ordered()` 的等价约束满足
    （`(status in {AVAILABLE, EPHEMERAL}) == bool(raw_output_refs)`）。
    本用例把该既有防御钉住，防止它被后续重构悄悄放宽。
    """
    with pytest.raises(ValidationError, match="available archive requires stream references"):
        ObservationRecord(
            observation_id="obs:liar",
            request_id="request:archive",
            case_id=CASE_ID,
            device="CE",
            operation="READ_BGP_PEER_STATUS",
            status="SUCCEEDED",
            collected_at=datetime.now(UTC),
            raw_archive_status="AVAILABLE",
            raw_output_refs=(),
        )


def test_unavailable_records_are_not_archive_checked(store: SQLiteDomainStore) -> None:
    """不宣称归档的观测照常写入 —— 核对只约束"宣称"，不约束"没宣称"。"""
    with store.transaction() as tx:
        tx.append_observation(unarchived())
    with store.transaction(write=False) as tx:
        (stored,) = tx.observations(CASE_ID)
    assert stored.raw_archive_status == "UNAVAILABLE"
    assert stored.raw_output_refs == ()


def test_archive_is_resolved_in_the_records_own_case(store: SQLiteDomainStore) -> None:
    """归档按 `record.case_id` 分区解析，不能借用别的 Case 的 blob。"""
    data = b"stolen banner\n"
    digest = store.raw_outputs(OTHER_CASE).put(data)
    with pytest.raises(ContractViolation, match="OBSERVATION_ARCHIVE_MISSING"):
        with store.transaction() as tx:
            tx.append_observation(archived(digest, len(data), case_id=CASE_ID))

    # 同一摘要归档在本 Case 之后才可写入。
    store.raw_outputs(CASE_ID).put(data)
    with store.transaction() as tx:
        tx.append_observation(archived(digest, len(data), case_id=CASE_ID))


def test_unsafe_archive_permissions_are_rejected(store: SQLiteDomainStore) -> None:
    """归档文件对 group/other 可读写 → 拒绝（审计要求的"文件属性"维度）。"""
    data = b"banner\n"
    digest = store.raw_outputs(CASE_ID).put(data)
    (blob,) = store.raw_outputs(CASE_ID)._root.rglob(digest)
    blob.chmod(0o644)

    with pytest.raises(ContractViolation, match="OBSERVATION_ARCHIVE_UNSAFE_FILE"):
        with store.transaction() as tx:
            tx.append_observation(archived(digest, len(data)))


def test_commit_does_not_rehash_content(store: SQLiteDomainStore) -> None:
    r"""入库期的边界：**不重算摘要**，只核对存在性与大小。

    这条用例刻意断言"内容被改写但大小不变 → 提交期不拒绝"，因为那正是设计
    分工：提交期做 O(1) 廉价核对，避免每次事务把整份回显再读一遍；内容保真
    由**消费期** `RawOutputStore._verified()` 重算摘要来保证。

    如果哪天有人为了"让写入更严格"把重算塞进提交路径，这条用例会失败，
    提醒他先重新评估 I/O 放大与由此引入的提交期失败面。
    """
    data = b"peer state Established\n"
    digest = store.raw_outputs(CASE_ID).put(data)
    (blob,) = store.raw_outputs(CASE_ID)._root.rglob(digest)
    blob.write_bytes(data.replace(b"Established", b"Idle......."))  # 等长改写
    assert blob.stat().st_size == len(data)

    with store.transaction() as tx:
        tx.append_observation(archived(digest, len(data)))

    # 但真正消费内容时一定暴露：读取路径重算摘要。
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_DIGEST_MISMATCH"):
        store.raw_outputs(CASE_ID).read_range(digest, len(data), 0, 4)


def test_unbound_archive_root_skips_the_check(tmp_path: Path) -> None:
    """未绑定归档根的事务（纯内存装配）跳过核对 —— 是"不适用"，不是"通过"。"""
    (tmp_path / "cases").mkdir()
    store = SQLiteDomainStore(tmp_path / "cases" / "state.sqlite3")
    with store.transaction(write=False) as tx:
        detached = DomainTransaction(tx._db)
    detached._require_archive_available(archived("c" * 64, 1))
