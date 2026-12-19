"""Static Agent communication contracts. Execution identity belongs to Host."""

from typing import Literal

from pydantic import Field

from anthill.contracts.base import ProposalText as Text
from anthill.contracts.base import StrictModel

Coverage = Literal["FULL_MECHANISM", "PARTIAL"]
Verdict = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]


class Request(StrictModel):
    """Open a request for a reply from Scoping or independent verification by HVA.
    Returns an open ID and delivery status. Equivalent open requests are reused.
    For reassessment, identify the disputed relation and leave independent judgment open."""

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
    """Reply to a delivered open request. Acceptance closes that request and returns
    a message ID. Rejection leaves an open request unresolved. For HVA, assess
    the requested version independently. Use inform for separate findings."""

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
    """Queue a notification with note or references. A message ID confirms enqueueing,
    not delivery. This neither opens nor closes a request. Use report to reply."""

    receiver: Text = Field(
        description="Another role (GDA, Scoping or an unambiguous assigned HVA)."
    )
    references: list[Text] = Field(
        default_factory=list, description="Knowledge references to share."
    )
    note: Text | None = Field(None, description="Optional notification.")


class Handoff(StrictModel):
    """Transfer ownership from Scoping to GDA when physical context suffices.
    Check excluded references even on success. A required handoff may proceed
    with an empty selection."""

    receiver: Text = Field(description="Use diagnosis.general (GDA).")
    references: list[Text] = Field(
        description="Select the smallest relevant physical subgraph using current node or "
        "edge IDs. Include at least one valid reference unless handoff is required. "
        "Other recorded topology remains available for later queries."
    )


COMMUNICATION_ACTIONS = {"request": Request, "report": Report, "inform": Inform, "handoff": Handoff}
