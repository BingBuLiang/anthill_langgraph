"""Static Agent communication contracts. Execution identity belongs to Host."""

from typing import Literal

from pydantic import Field

from anthill.contracts.base import ProposalText as Text
from anthill.contracts.base import StrictModel

Coverage = Literal["FULL_MECHANISM", "PARTIAL"]
Verdict = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]


class Request(StrictModel):
    """Ask another agent to investigate a specific question.

    Ask Scoping to discover or clarify physical connectivity.

    GDA can ask HVA to independently evaluate a testable causal
    hypothesis, including when evidence is incomplete, necessary
    conditions remain unresolved, or competing explanations exist.

    HVA independently investigates supporting evidence and
    counterevidence. The hypothesis does not need to be confirmed
    before requesting verification. For reassessment, identify the
    disputed relation in instruction and leave independent judgment open.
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
    """Transfer ownership with the minimum references needed for the receiving agent to continue its work."""

    receiver: Text = Field(description="Recipient role ID.")
    references: list[Text] = Field(
        description="Select only the references necessary for the recipient "
            "to continue its work. "
            "For Scoping, select the minimal relevant physical topology "
            "from the current topology overview or query_topology. "
            "Prefer physical edge IDs. Include node IDs only when necessary "
            "to represent devices not covered by the selected edges. "
            "Topology records retain their supporting evidence. "
            "Do not repeat Evidence IDs solely to preserve provenance. "
            "Include delivered Evidence IDs only when indispensable "
            "information cannot be represented by topology references."
    )


COMMUNICATION_ACTIONS = {"request": Request, "report": Report, "inform": Inform, "handoff": Handoff}
