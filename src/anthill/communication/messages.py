"""Static Agent communication contracts. Execution identity belongs to Host."""

from typing import Literal

from pydantic import Field

from anthill.contracts.base import ProposalText as Text
from anthill.contracts.base import StrictModel

Coverage = Literal["FULL_MECHANISM", "PARTIAL"]
Verdict = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]


class Request(StrictModel):
    """Request physical topology exploration from Scoping or independent investigation
    of one hypothesis version by HVA, even without direct evidence or with competing
    explanations. HVA examines support, counterevidence and unresolved causal conditions.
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
            "For HVA, copy one current, delivered, shareable hypothesis version (H1@1) "
            "from update_hypothesis. Do not construct it from prose. "
            "Omit for Scoping."
        ),
    )

    references: list[Text] = Field(
        default_factory=list,
        description=(
            "Share relevant authorized Evidence IDs, including conflicting findings "
            "when available. The recipient can independently obtain more evidence."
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
    """Reply to a delivered open request with findings. HVA assesses the requested
    hypothesis version independently. Preserve unresolved conditions without forcing
    a definitive judgment. Acceptance closes the request and returns a message ID.
    Rejection leaves an open request unresolved. Use inform for separate findings."""

    request_id: Text = Field(description="ID of an open REQUEST delivered to you for reply.")
    references: list[Text] = Field(
        default_factory=list,
        description="HVA cites distinct current, delivered, grounded Claims (C1@1) "
        "at either coverage. "
        "At least one is required unless the verdict is UNDETERMINED. " + SCOPING_REPORT_REFERENCES,
    )
    coverage: Coverage | None = Field(
        None,
        description="Required for HVA. Omit for Scoping. Scope concerns the requested mechanism, "
        "independent of confidence or device coverage. "
        "FULL_MECHANISM means the entire requested mechanism was assessed. PARTIAL means "
        "only some premises or causal links were assessed.",
    )
    verdict: Verdict | None = Field(
        None,
        description="Required for HVA. Omit for Scoping. Judge the assessed scope independently. "
        "For SUPPORTED or REFUTED, you must have received at least one complete Evidence "
        "excerpt underlying the cited Claims. "
        "SUPPORTED means sufficient support. REFUTED means contradicted by evidence. "
        "PROVISIONAL means directional support with material gaps. UNDETERMINED means "
        "no reliable directional judgment.",
    )
    reason: Text | None = Field(
        None,
        description="Required for HVA. Explain devices, features and conditions actually assessed, "
        "decisive evidence, counterevidence and unknowns that may change the verdict. "
        "Required for Scoping "
        "when no topology references are supplied.",
    )


class Inform(StrictModel):
    """Proactively notify another agent of newly discovered anomalies, unexpected
    configurations, contradictory evidence, potential fault mechanisms, or unresolved
    issues that may affect the diagnosis.

    Share important findings promptly, even if they fall outside your current assignment.
    Do not wait for the investigation to finish or the root cause to be confirmed.

    Clearly distinguish observed facts from speculation. Identify the affected devices
    or features, describe the anomaly and its potential impact, and include supporting
    references when available.

    Sending a notification does not change your assignment or close an active request.
    Continue your assigned investigation after sending it."""

    receiver: Text = Field(
        description="Another role (GDA, Scoping or an unambiguous assigned HVA)."
    )
    references: list[Text] = Field(
        default_factory=list,
        description="Share authorized Evidence IDs or current, delivered topology IDs, Claim "
        "versions or Hypothesis versions permitted for the recipient.",
    )
    note: Text | None = Field(None, description="Describe the finding and why it matters to the recipient.")


class Handoff(StrictModel):
    """Hand off as soon as GDA can start investigating with the supported physical scope.
    Reuse device and link IDs from physical_scope directly when available.
    Leave optional branches and logical behavior to GDA, who can request more physical details.
    Check excluded references even on success.
    A required handoff may proceed with an empty selection."""

    receiver: Text = Field(description="Use diagnosis.general (GDA).")
    references: list[Text] = Field(
        description="Use current node or edge IDs for the smallest relevant physical subgraph. "
        "Include at least one valid reference unless handoff is required. "
        "Other recorded topology remains available for later queries."
    )


COMMUNICATION_ACTIONS = {"request": Request, "report": Report, "inform": Inform, "handoff": Handoff}
