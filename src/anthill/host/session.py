"""Private interaction references for one role in a Case."""

from dataclasses import dataclass, field
from json import JSONDecodeError, loads

from anthill.contracts.communication import CommunicationEnvelope
from anthill.contracts.errors import ContractViolation


@dataclass
class RoleSession:
    """Index original private records without copying raw material into the next lease."""

    active: bool = False
    recovered_length: bool = False
    # References to the committed envelopes only. Never transfer an activation's authority.
    messages: dict[str, CommunicationEnvelope] = field(default_factory=dict)
    # Only positions survive a change of execution grant. No text or receipt IDs.
    windows: dict[tuple[str, int, int], str] = field(default_factory=dict)
    interactions: list[dict] = field(default_factory=list)
    previous: tuple[dict, ...] = ()

    def note_message(self, envelope: CommunicationEnvelope) -> None:
        if self.messages.setdefault(envelope.message_id, envelope) != envelope:
            raise ContractViolation("COMMUNICATION_ACTION_CONFLICT")

    def remember(self, kind: str, invocation: str, message: dict, record: dict) -> None:
        if record.get("status") not in {"SAVED", "SAVED_WITH_OMISSION"}:
            return
        if kind == "assistant_received":
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                    continue
                self.interactions.append({
                    "invocation": invocation, "call_id": call.get("id"),
                    "tool": call["function"].get("name"), "assistant": record,
                })
        elif kind == "tool_outcome":
            for row in reversed(self.interactions):
                if (row["invocation"], row["call_id"]) != (invocation, message.get("tool_call_id")):
                    continue
                row["outcome"] = record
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
