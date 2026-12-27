"""Independent PoS scoring and Wink receipt rules for read-only diagnosis.

No datastore, provider, role authority, or presentation state is owned here.
"""

from dataclasses import dataclass
from hashlib import sha256
from json import dumps

WINDOW = 8
MIN_WINDOW = 3
EARLY_STAGNATION = 0.75
MAX_LAG = 4
DISTANCE = 0.15
HEALTH = 0.25
RECURRENCE = 0.75
INVESTIGATION_ROUNDS = 4
INVESTIGATION_LOOKBACK = 8

READ_ONLY = frozenset({
    "read_cli", "read_observation", "search_observations", "inspect_evidence",
    "read_evidence", "search_evidence",
    "query_topology", "recall_context",
})
_DENIALS = frozenset({
    "COMMAND_FAMILY_DENIED", "COMMAND_NOT_SUPPORTED", "READ_POLICY_DENIED",
    "DEVICE_NOT_AUTHORIZED", "OUTSIDE_READ_SCOPE", "CAPABILITY_DENIED",
})


@dataclass(frozen=True)
class World:
    entities: frozenset[str]
    states: frozenset[str]
    relations: frozenset[str]

    @property
    def known(self):
        return bool(self.entities or self.states or self.relations)

    def distance(self, other):
        def jaccard(left, right):
            union = left | right
            return 1 - len(left & right) / len(union) if union else 0

        return (jaccard(self.entities, other.entities) + jaccard(self.states, other.states)
                + jaccard(self.relations, other.relations)) / 3


@dataclass(frozen=True)
class Sample:
    full: World
    focus: World | None
    epistemic: frozenset[str]
    action: frozenset[str]
    progress: int | None


@dataclass(frozen=True)
class Score:
    valid: int
    p_e: float | None = None
    p_a: float | None = None
    s: float | None = None
    r: float | None = None
    lag: int | None = None
    h: float | None = None
    pattern: str | None = None
    gap: str | None = None


def score(samples, *, minimum=WINDOW) -> Score:
    """Keep the eight-sample reference score. Live callers may opt into a shorter start."""
    if not MIN_WINDOW <= minimum <= WINDOW:
        raise ValueError("Invalid PoS window minimum")
    window = [row for row in samples if row.progress is not None
              and row.focus is not None and row.focus.known][-WINDOW:]
    size = len(window)
    if size < minimum:
        return Score(size)

    def persistence(attribute):
        sets = [getattr(row, attribute) for row in window]
        start = sets[0]
        return len(start.intersection(*sets[1:])) / len(start) if start else 0

    p_e, p_a = persistence("epistemic"), persistence("action")
    stagnation = 1 - sum(row.progress for row in window) / size
    focused = [row.focus for row in window]
    # Do not infer a cycle from a single matching pair in a short history.
    lags = [
        sum(a.distance(b) <= DISTANCE for a, b in zip(focused, focused[lag:], strict=False))
        / (size - lag)
        for lag in range(1, min(MAX_LAG, size // 2) + 1)
    ]
    recurrence = max(lags)
    lag = lags.index(recurrence) + 1
    health = 1 - max(p_e, p_a) * max(stagnation, recurrence)
    last = window[-1]
    gap = ("epistemic" if last.epistemic and (p_e >= p_a or not last.action)
           else "action" if last.action else None)
    pattern = None
    if health <= HEALTH and gap:
        if last.full.distance(window[-2].full) <= DISTANCE:
            pattern = "Static"
        elif recurrence >= RECURRENCE and lag > 1:
            pattern = "Cycle"
        elif focused[-1].distance(focused[-2]) <= DISTANCE:
            pattern = "Drift"
        else:
            pattern = "Unclassified"
    return Score(size, p_e, p_a, stagnation, recurrence, lag, health, pattern, gap)


@dataclass(frozen=True)
class Receipt:
    identity: str | tuple
    result: tuple
    repeat: bool = False
    denied: bool = False
    blocked: bool = False
    seen: bool = False
    complete: bool = False
    restored: bool = False
    refresh: bool = False


def _digest(value):
    return sha256(dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def receipt(action, identity=None) -> Receipt | None:
    """Use stable archive/result fields, never delivery status or free-form error text."""
    name = action.get("name")
    if name not in READ_ONLY:
        return None
    r = action.get("result")
    r = r if isinstance(r, dict) else {}
    identity = identity if identity is not None else name
    code = action.get("reason_code")
    if action.get("outcome") == "REJECTED" and code in _DENIALS:
        return Receipt(identity, ("denied", code, r.get("code")), denied=True)
    if action.get("outcome") != "EXECUTED" or r.get("error_code"):
        return None
    if r.get("status") in {"FAILED", "READ_FAILED", "HISTORICAL_ONLY", "REJECTED"}:
        return None
    if name in {"read_observation", "read_cli", "inspect_evidence", "read_evidence"}:
        obs, stream = r.get("observation_id"), r.get("stream")
        lo, hi = r.get("start_byte"), r.get("end_byte")
        version = r.get("_archive_digest") or r.get("_source_digest") or r.get("archive_revision")
        checksum = r.get("_slice_digest")
        if checksum is None and version is None and isinstance(r.get("text"), str):
            checksum = _digest(r["text"])
        if (not obs or not stream or type(lo) is not int or type(hi) is not int
                or not 0 <= lo < hi or not (version or checksum)):
            return None
        q = r.get("request")
        refresh = isinstance(q, dict) and bool(q.get("refresh") or q.get("refresh_reason"))
        return Receipt(identity, ("span", obs, stream, lo, hi, version, checksum), blocked=refresh)
    if name == "search_observations":
        if "feedback" in action and isinstance(r.get("matches"), list):
            # Reused pages omit text. The tool verifies the same archived sources and
            # the visible ranges before issuing UNCHANGED, including for empty pages.
            facts = action.get("runtime_facts", {})
            reused = r.get("status") == "UNCHANGED" and isinstance(facts.get("reuse_ranges"), list)
            if not reused and not (r.get("status") == "SUCCEEDED" and facts.get("search_sources")):
                return None
            hits = [{k: v for k, v in hit.items() if k != "text"} for hit in r["matches"]]
            return Receipt(identity, (
                "search", identity, r.get("next_page"), r.get("truncated"), _digest(hits),
            ), repeat=reused)
        scanned = r.get("scanned_range")
        if (not r.get("observation_id") or not r.get("archive_revision")
                or not isinstance(scanned, (tuple, list)) or len(scanned) != 2):
            return None
        return Receipt(identity, (
            "search", r["observation_id"], r.get("stream"), r["archive_revision"], tuple(scanned),
            r.get("next_cursor"), _digest(r.get("matches", ())),
        ), repeat=r.get("status") == "REUSED_QUERY")
    if name == "query_topology" and "nodes" in r and "edges" in r and not r.get("truncated"):
        return Receipt(identity, ("topology", _digest((r["nodes"], r["edges"]))))
    return None


def short_repeat(previous, current) -> bool:
    return bool(previous and len(previous) == len(current) and all(
        a is not None and b is not None and not b.blocked
        and a.identity == b.identity and a.result == b.result and (b.repeat or b.denied)
        for a, b in zip(previous, current, strict=True)
    ))


def repeated_unchanged_evidence(previous, current) -> bool:
    """Each host-proven action is a canonical selection; batch multiplicity matters."""
    return bool(previous and current and sorted(previous) == sorted(current))


def stalled_investigation(history) -> bool:
    """An unchanged judgment plus multiple proven visits, including a non-adjacent one."""
    tail = history[-INVESTIGATION_LOOKBACK:]
    recent = tail[-INVESTIGATION_ROUNDS:]
    if len(recent) < INVESTIGATION_ROUNDS:
        return False
    judgment = recent[0][0]
    if not judgment or any(item[0] != judgment for item in recent):
        return False
    revisits, nonadjacent = 0, False
    start = len(tail) - INVESTIGATION_ROUNDS
    for i, (_, _, already_seen) in enumerate(recent, start):
        if already_seen:
            revisits += 1
        if any(already_seen & windows for _, windows, _ in tail[:max(0, i - 1)]):
            nonadjacent = True
    return revisits >= 2 and nonadjacent


def evidence_guidance(*, chinese):
    if chinese:
        return ("这两次登记都没有产生新证据。请复用已有证据，核对所选范围是否"
                "确实包含待验证的事实；如果只选中了命令标题，请重新定位相关内容。")
    return ("Neither of the last two registrations created evidence. Reuse existing evidence "
            "and check that the selection actually contains the fact being tested. If it only "
            "contains a command heading, locate the relevant lines instead.")


def stalled_guidance(*, report, low_budget, chinese):
    if chinese:
        tip = "当前判断与待核实问题已连续多轮未变。请指出哪项缺失证据能改变结论。"
        if report:
            tip += ("若已能评估委托，请优先报告已核实内容、反证和未决项；允许部分覆盖或无法确定。"
                    if low_budget else
                    "若材料已足以评估委托，请报告支持、反证和未决项；允许部分覆盖或无法确定。")
        return tip
    tip = ("The assessment and open gap have stayed the same across several checks. "
           "Identify which missing fact would change the assessment.")
    if report:
        tip += (" If the assignment can already be assessed, prioritize reporting "
                "what is verified, counterevidence, and open conditions. "
                "Partial or undetermined is valid."
                if low_budget else
                " If the evidence is sufficient to assess the assignment, report support, "
                "counterevidence, and open conditions. Partial or undetermined is valid.")
    return tip


def suppression(previous: tuple[int, ...], current: int) -> str | None:
    if len(previous) >= 2:
        return "REMINDER_LIMIT"
    if previous and current - previous[-1] < 2:
        return "COOLDOWN"
    return None


def task_guidance(*, scoping: bool, delegated: bool, denied: bool, chinese: bool) -> str:
    """Suggest a change of direction without selecting a cause or forcing a handoff."""
    if chinese:
        lead = "重复的命令被拒绝，不能作为设备证据。" if denied else "重复检查没有带来新进展。"
        if scoping:
            finish = "向委托方报告已知拓扑和未决项。" if delegated else "范围明确后再交接。"
            return lead + "复用已有回显，核实尚未确认的相邻设备或链路。只记录有据的拓扑。" + finish
        return lead + ("复用已有证据，指出当前假设尚未解释的现象。"
                       "换一项能区分其他解释的检查，或验证仍未排除的独立故障。")
    lead = ("Repeated denials are not device evidence. " if denied
            else "Repeated checks have not advanced the investigation. ")
    if scoping:
        finish = ("Report the supported topology and open gaps to the requester." if delegated
                  else "Record only supported topology and hand off when the scope is clear.")
        return lead + "Reuse observations and check an unresolved neighbor or link. " + finish
    return lead + (
        "Reuse the evidence and identify what the current hypothesis leaves unexplained. "
        "Choose a check that distinguishes alternatives or verify another possible fault."
    )


def guidance(pattern, receipts, *, report: bool, chinese: bool) -> str:
    denied = any(row is not None and row.denied for row in receipts)
    repeated = any(row is not None and row.repeat and not row.denied for row in receipts)
    if chinese:
        lead = {
            "Static": "当前检查未改变关键判断。",
            "Cycle": "一组检查反复回到相同状态。",
            "Drift": "调查内容有变化，但受托假设的关键条件仍未澄清。",
            "Unclassified": "受托假设仍有关键条件未澄清。",
        }.get(pattern, "")
        if pattern == "short_repeat":
            if repeated:
                lead += "刚才的检查没有提供新材料。"
            if denied:
                lead += "相同命令再次被拒；这不是设备证据。"
        result = lead + "请指出尚缺的必要条件，换一个能区分候选解释的检查，或复用已有依据。"
        return result + ("若无法补查，请按实际覆盖范围报告反证或未决条件，不要强行支持。"
                         if report else "")
    lead = {
        "Static": "Recent checks did not change the key finding. ",
        "Cycle": "A group of checks keeps returning to the same state. ",
        "Drift": "The investigation changed, but not the necessary condition for this hypothesis. ",
        "Unclassified": "A necessary condition for this hypothesis remains unresolved. ",
    }.get(pattern, "")
    if pattern == "short_repeat":
        if repeated:
            lead += "The repeated check added no material. "
        if denied:
            lead += "The repeated command denial is not device evidence. "
    result = lead + (
        "Name the necessary condition still missing and choose a different check that can "
        "distinguish the explanations, or reuse what you already know."
    )
    if report:
        result += (
            " If further checks are not possible, report counterevidence or the open gap "
            "at its actual coverage; do not assume support."
        )
    return result
