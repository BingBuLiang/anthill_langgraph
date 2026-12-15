"""Static Agent communication contracts. Execution identity belongs to Host."""

from typing import Literal

from pydantic import Field

from anthill.contracts.base import ProposalText as Text
from anthill.contracts.base import StrictModel

Coverage = Literal["FULL_MECHANISM", "PARTIAL"]
Verdict = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]


class Request(StrictModel):
    """Delegate one hypothesis to HVA or additional exploration to Scoping without waiting."""

    receiver: Text = Field(description="Recipient role ID.")
    hypothesis: Text | None = Field(None, description="One hypothesis for HVA verification.")
    targets: list[Text] = Field(
        default_factory=list, description="Topology focus, never access restrictions."
    )
    instruction: Text | None = Field(None, description="Question or investigation purpose.")


class Report(StrictModel):
    """Answer one delivered open request. HVA supplies coverage, verdict and independent reasoning."""

    request_id: Text = Field(description="Delivered open request ID.")
    references: list[Text] = Field(
        default_factory=list, description="HVA Claims or Scoping topology objects."
    )
    coverage: Coverage | None = Field(None, description="Extent of the mechanism evaluated by HVA.")
    verdict: Verdict | None = Field(None, description="Independent HVA judgment.")
    reason: Text | None = Field(
        None, description="Reasoning, counterevidence and material limitations."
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
        description="Select relevant references. Scoping selects topology IDs from query_topology."
    )


COMMUNICATION_ACTIONS = {"request": Request, "report": Report, "inform": Inform, "handoff": Handoff}
