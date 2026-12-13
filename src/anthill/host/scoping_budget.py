"""Host resource constraints and archive bounds for real Scoping invocations."""

from dataclasses import dataclass
from math import isfinite

from anthill.contracts.enums import BudgetResource
from anthill.contracts.topology_update import MAX_STRUCTURAL_ASSERTIONS

SCOPING_BATCH_UPDATES = 1
SCOPING_BATCH_HANDOFFS = 1
SCOPING_BATCH_INDEPENDENT_ACTIONS = 4
SCOPING_MAX_RETRIES = 1


@dataclass(frozen=True, slots=True)
class ScopingLimits:
    max_reads: int | None = None
    max_calls: int | None = 18
    max_accesses: int | None = None
    max_raw_bytes: int | None = 64 * 1024
    seconds: float | None = 180
    case_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 3),
        (BudgetResource.NETWORK_READ, 2),
        (BudgetResource.EVIDENCE_ACCESS, 16),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 16 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 32 * 1024),
    )
    parent_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 1),
        (BudgetResource.EVIDENCE_ACCESS, 1),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 2 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 4 * 1024),
    )
    working_set_bytes: int | None = None
    wide_topology: bool = False

    def __post_init__(self) -> None:
        if any(value is not None and (type(value) is not int or value < 0) for value in (
            self.max_reads, self.max_calls, self.max_accesses, self.max_raw_bytes,
        )):
            raise ValueError("Scoping limits must be nonnegative")
        if self.working_set_bytes is not None and (
            type(self.working_set_bytes) is not int or self.working_set_bytes <= 0
        ):
            raise ValueError("Scoping working_set_bytes must be a positive integer")
        if self.seconds is not None and (not isfinite(self.seconds) or self.seconds <= 0):
            raise ValueError("Scoping needs a positive time limit")
        for reserve in (self.case_reserve, self.parent_reserve):
            if len(dict(reserve)) != len(reserve) or any(amount < 0 for _, amount in reserve):
                raise ValueError("Scoping reserves must be unique and nonnegative")


INITIAL_SCOPING_LIMITS = ScopingLimits(max_calls=8, max_raw_bytes=24 * 1024)

RESEARCH_SCOPING_LIMITS = ScopingLimits(
    max_reads=None, max_calls=None, max_accesses=None, max_raw_bytes=None, seconds=None, wide_topology=True,
)

DELEGATED_SCOPING_LIMITS = ScopingLimits(
    max_calls=12, seconds=60,
    case_reserve=((BudgetResource.LLM_CALL, 1),),
)


def scoping_archive_record_limit(attempts: int) -> int:
    """Bound private records from the Initial pass's fixed call allowance.

    Each charged attempt can yield one trusted assistant. An admitted batch
    contributes up to six native outcomes (including one aggregate), plus four
    private assertion outcomes with no synthetic native tool messages.
    Feedback wire is recorded once per later attempt, including retries; there
    is no prior feedback on the first attempt. Reserve its unused slot for a
    final eligible wire captured before a debit that fails. Terminal handoff
    uses a batch slot; the Case termination event resides in ordinary Trace.
    """
    outcomes = SCOPING_BATCH_UPDATES + SCOPING_BATCH_HANDOFFS + SCOPING_BATCH_INDEPENDENT_ACTIONS
    return attempts * (1 + outcomes + MAX_STRUCTURAL_ASSERTIONS + 1)
