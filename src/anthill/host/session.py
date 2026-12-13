"""Private interaction references for one role in a Case."""

from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from json import JSONDecodeError, loads
from typing import TYPE_CHECKING

from anthill.communication.messages import CommunicationEnvelope
from anthill.contracts.errors import ContractViolation, DomainError

if TYPE_CHECKING:
    from anthill.host.structured import NativeHistoryBatch


@dataclass
class RoleSession:
    """Index original private records without copying raw material into the next lease."""

    active: bool = False
    recovered_length: bool = False
    # References to the committed envelopes only. Never transfer an activation's authority.
    messages: dict[str, CommunicationEnvelope] = field(default_factory=dict)
    # Only positions survive a change of execution grant. No text or receipt IDs.
    windows: dict[tuple[str, int, int], str] = field(default_factory=dict)
    # The archive is authoritative. Keep every frame address, not just the bounded tool summary.
    records: dict[tuple[str | None, str], list[tuple[str, dict]]] = field(default_factory=dict, repr=False)
    interactions: list[dict] = field(default_factory=list)
    # These wire projections and proofs expire with the grant, unlike the Case record index.
    native_history: list["NativeHistoryBatch"] = field(default_factory=list, repr=False)
    initial_history: list[dict] = field(default_factory=list, repr=False)
    initial_proofs: list[Callable[[], None]] = field(default_factory=list, repr=False)
    previous: tuple[dict, ...] = ()

    def note_message(self, envelope: CommunicationEnvelope) -> None:
        if self.messages.setdefault(envelope.message_id, envelope) != envelope:
            raise ContractViolation("COMMUNICATION_ACTION_CONFLICT")

    def authorized_history(
        self, actor: str, *, invocation: str | None = None,
    ) -> Iterator["NativeHistoryBatch"]:
        for batch in self.native_history:
            if invocation is not None and batch.invocation != invocation:
                continue
            try:
                batch.require_authority(actor)
            except DomainError:
                continue
            yield batch

    def permits_history_source(self, actor: str, commit: dict) -> bool:
        """Match both the actual invocation and its provider call, not just a reused tool id."""
        invocation = commit.get("invocation")
        if not invocation:
            return False
        candidates = [
            batch for batch in self.native_history
            if batch.actor == actor and batch.invocation == invocation
        ]
        if len(candidates) != 1:
            return False
        batch = candidates[0]
        if not any(call["id"] == commit.get("tool_call_id") for call in batch.messages[0].get("tool_calls", ())):
            return False
        try:
            batch.require_authority(actor)
        except DomainError:
            return False
        return True

    def release_grant(self) -> None:
        self.native_history.clear()
        self.initial_history.clear()
        self.initial_proofs.clear()

    def remember(
        self, kind: str, invocation: str, message: dict, record: dict, *, actor: str | None,
    ) -> None:
        if record.get("status") not in {"SAVED", "SAVED_WITH_OMISSION"}:
            return
        self.records.setdefault((actor, invocation), []).append((kind, deepcopy(record)))
        if kind == "assistant_received":
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                    continue
                self.interactions.append({
                    "invocation": invocation, "call_id": call.get("id"),
                    "tool": call["function"].get("name"), "actor": actor,
                })
        elif kind == "tool_outcome":
            for row in reversed(self.interactions):
                if (row["actor"], row["invocation"], row["call_id"]) != (
                    actor, invocation, message.get("tool_call_id"),
                ):
                    continue
                try:
                    result = loads(message["content"])
                except (KeyError, JSONDecodeError, TypeError):
                    return
                if isinstance(result, dict):
                    for key in ("status", "executed", "code", "committed"):
                        if key in result:
                            row[key] = result[key]
                return

    def recover_length(self, code: str) -> bool:
        if code != "MODEL_TOOL_RESPONSE_TRUNCATED" or self.recovered_length:
            return False
        self.recovered_length = True
        return True

    def project(self) -> dict:
        context: dict = {"prior_role_interactions": self.previous} if self.previous else {}
        if self.recovered_length:
            context["response_limit"] = "A response exceeded the output limit and was discarded. Use shorter calls."
        return context
