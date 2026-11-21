"""Own model resources and scientific operations common to HF and CHF."""

from dataclasses import dataclass

import provider_core.scientific as sdk
from provider_core.contribution_errors import ScientificRejection

from .scientific_state import PreparedNmrpeakInput, dispose_prepared_input


@dataclass(frozen=True, slots=True)
class PreparationReport:
    """Tokenizer token count before special tokens and padding are added."""

    token_count: int


@dataclass(frozen=True, slots=True)
class GeneratedCandidates:
    """Complete ordered raw strings; public report construction belongs to service."""

    smiles: tuple[str, ...]


class NmrpeakContribution(sdk.Contribution):
    """Share state custody and execution while concrete families compose their model."""

    prepared_type = sdk.StateType(value_type=PreparedNmrpeakInput)
    prepared = prepared_type.output(dispose=dispose_prepared_input)
    candidate = prepared_type.input(use=sdk.StateUse.CONSUME)

    def __init__(self, *, checkpoint_ref: str) -> None:
        super().__init__()
        self.checkpoint_ref = checkpoint_ref
        self.stack = None
        self.runtime = None

    def close(self) -> None:
        if self.stack is not None:
            self.stack.close()
        self.runtime = None

    def _prepare(self, model_input: object) -> sdk.ScientificReturn[PreparationReport]:
        """Keep encoded input in child custody; only token-limit refusals are correctable."""

        from families.nmrpeak.runner_runtime import NmrpeakRuntimeInputRejected
        from .input_rejection import NmrpeakInputRejectionReason

        try:
            prepared = self.runtime.prepare(model_input)
        except NmrpeakRuntimeInputRejected as error:
            if error.reason is NmrpeakInputRejectionReason.TOKEN_LIMIT_EXCEEDED:
                raise ScientificRejection(code="token_limit_exceeded", message=str(error)) from None
            raise
        return sdk.ScientificReturn(
            value=PreparationReport(token_count=prepared.token_count),
            states=(self.prepared.returned(value=prepared),),
        )

    @sdk.operation(state_inputs=(candidate,))
    def generate(self, *, candidate: PreparedNmrpeakInput) -> GeneratedCandidates:
        """Generate from the exact admitted tensor, preserving all strings and order."""

        return GeneratedCandidates(smiles=tuple(self.runtime.generate(candidate)))
