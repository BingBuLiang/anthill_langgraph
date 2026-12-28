"""Registry declaration for the Host-owned terminal operation."""

from anthill.reasoning.result_proposals import Finish


class FinishDiagnosisTool:
    name = "finish_diagnosis"
    input_model = Finish
    description = (
        "Finish the diagnosis using saved Results. Call alone in a later turn. "
        "Select all valid CONCLUDE IDs. Only when no useful investigation or waiting remains, "
        "give reason and unresolved for PARTIAL. A saved PARTIAL may supply the gaps. "
        "Only in FINALIZING may time alone justify PARTIAL (reason=TIME_BUDGET). "
        "Select ABSTAIN alone."
    )
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        # The Host dispatches this operation with the persisted turn identity.
        raise RuntimeError("FINISH_REQUIRES_HOST_DISPATCH")
