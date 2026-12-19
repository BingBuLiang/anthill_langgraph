"""Static Agent communication contracts. Execution identity belongs to Host."""

from typing import Literal

from pydantic import Field

from anthill.contracts.base import ProposalText as Text
from anthill.contracts.base import StrictModel

Coverage = Literal["FULL_MECHANISM", "PARTIAL"]
Verdict = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]


class Request(StrictModel):
    """Ask Scoping about physical connectivity or HVA to test a causal hypothesis
    even with incomplete evidence or competing explanations. HVA investigates
    support and counterevidence. For reassessment, name the disputed relation
    in instruction and leave independent judgment open.
    """

    receiver: Text = Field(
        description=(
            "Recipient role ID. Use diagnosis.verifier for independent "
            "hypothesis verification by HVA, or diagnosis.scoping "
            "for additional physical topology exploration with targets or instruction."
        )
    )

    hypothesis: Text | None = Field(
        None,
        description=(
            "For HVA, provide exactly one current, delivered hypothesis "
            "reference authorized for sharing. Use the versioned reference "
            "returned by record_hypotheses or revise_hypothesis. "
            "The hypothesis may still be uncertain or partially supported. "
            "Do not construct a reference from a mechanism description. "
            "Omit for Scoping."
        ),
    )

    references: list[Text] = Field(
        default_factory=list,
        description=(
            "Optional delivered Evidence IDs relevant to the investigation. "
            "Share useful observations, including conflicting evidence "
            "when relevant. The recipient can independently obtain "
            "additional evidence."
        ),
    )

    targets: list[Text] = Field(
        default_factory=list,
        description=(
            "Relevant topology references that help identify the "
            "investigation focus. These are never access restrictions."
        ),
    )

    instruction: Text | None = Field(
        None,
        description=(
            "Describe the investigation question, purpose, or unresolved "
            "conditions. For HVA, leave the investigation method and "
            "verdict open. Do not prescribe a desired conclusion. "
            "For Scoping, provide targets or an instruction."
        ),
    )


SCOPING_REPORT_REFERENCES = (
    "For Scoping, cite only current, delivered topology node or edge IDs authorized for sharing. "
    "Do not cite Evidence IDs. If no such topology IDs are available, omit references and "
    "describe findings or limitations in reason."
)


VERIFICATION_FIELDS = ("coverage", "verdict", "reason")


class Report(StrictModel):
    """Report the outcome of an assigned investigation or independent verification. For HVA,
    evaluate the requested hypothesis independently, distinguish the extent of the evaluated
    mechanism from the verdict, and provide supporting references and reasoning as required.
    Preserve unresolved conditions rather than forcing a definitive judgment."""

    request_id: Text = Field(description="ID of an open REQUEST delivered to you for reply.")
    references: list[Text] = Field(
        default_factory=list,
        description="At either coverage, HVA cites distinct, delivered, current grounded Claims. "
        "At least one is required unless the verdict is UNDETERMINED. " + SCOPING_REPORT_REFERENCES,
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
    """Transfer ownership with the minimum references needed for the receiving agent to continue its work."""

    receiver: Text = Field(description="Recipient role ID.")
    references: list[Text] = Field(
        description="Transfer responsibility for the next stage of work to another agent."
                    "For Scoping, hand off to GDA when the known physical structure"
                    "is sufficient to begin diagnosis. The fault cause, configuration"
                    "correctness, protocol behavior, and traffic reachability may"
                    "remain unresolved."
                    ""
                    "Select the smallest relevant physical subgraph needed to"
                    "understand the devices and their physical interconnections."
                    "Other recorded topology remains available for later queries."
    )


COMMUNICATION_ACTIONS = {"request": Request, "report": Report, "inform": Inform, "handoff": Handoff}
