"""Static Agent communication contracts. Execution identity belongs to Host."""

from typing import Literal

from pydantic import Field

from anthill.contracts.base import ProposalText as Text
from anthill.contracts.base import StrictModel

Coverage = Literal["FULL_MECHANISM", "PARTIAL"]
Verdict = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]


class Request(StrictModel):
    """Request additional exploration from Scoping or independent verification from HVA
    without blocking further investigation. For HVA, reference one existing hypothesis
    using its returned versioned reference. Leave the independent judgment open."""

    receiver: Text = Field(
        description="HVA requires one hypothesis from GDA. Scoping requires targets or instruction."
    )
    hypothesis: Text | None = Field(
        None,
        description="A current, delivered hypothesis reference authorized for sharing. Use the "
        "version returned by record_hypotheses or revise_hypothesis. Required for HVA. "
        "Do not construct a reference from a mechanism description. Omit for Scoping.",
    )
    references: list[Text] = Field(
        default_factory=list, description="Delivered E IDs to share with the recipient."
    )
    targets: list[Text] = Field(
        default_factory=list, description="Topology focus, never access restrictions."
    )
    instruction: Text | None = Field(
        None,
        description="Question or purpose. For Scoping, supply targets or instruction.",
    )


class Report(StrictModel):
    """Report the outcome of an assigned investigation or independent verification. For HVA,
    evaluate the requested hypothesis independently, distinguish the extent of the evaluated
    mechanism from the verdict, and provide supporting references and reasoning as required.
    Preserve unresolved conditions rather than forcing a definitive judgment."""

    request_id: Text = Field(description="ID of an open REQUEST delivered to you for reply.")
    references: list[Text] = Field(
        default_factory=list,
        description="At either coverage, HVA cites distinct, delivered, current grounded Claims. "
        "At least one is required unless the verdict is UNDETERMINED. For Scoping, supply "
        "topology references or a reason.",
    )
    coverage: Coverage | None = Field(
        None,
        description="Required for HVA. Omit for Scoping. Scope of assessment, not confidence. "
        "FULL_MECHANISM means the entire requested mechanism was assessed. PARTIAL means "
        "only some premises or causal links were assessed.",
    )
    verdict: Verdict | None = Field(
        None,
        description="Required for HVA. Omit for Scoping. Judge the assessed scope independently. "
        "SUPPORTED means sufficient support. REFUTED means contradicted by evidence. "
        "PROVISIONAL means directional support with material gaps. UNDETERMINED means "
        "no reliable directional judgment.",
    )
    reason: Text | None = Field(
        None,
        description="Required for HVA. Explain the judgment, counterevidence, material limitations "
        "and unresolved causal conditions. Required for Scoping "
        "when no topology references are supplied.",
    )


class Inform(StrictModel):
    """Share at least one reference or a note without opening or closing a request."""

    receiver: Text = Field(description="Recipient role ID.")
    references: list[Text] = Field(
        default_factory=list, description="Knowledge references to share."
    )
    note: Text | None = Field(None, description="Optional notification.")


class Handoff(StrictModel):
    """Transfer ownership with selected relevant knowledge."""

    receiver: Text = Field(description="Recipient role ID.")
    references: list[Text] = Field(
        description="Select delivered E IDs or current node or edge IDs "
                    "from the current topology overview or query_topology."
    )


COMMUNICATION_ACTIONS = {"request": Request, "report": Report, "inform": Inform, "handoff": Handoff}
