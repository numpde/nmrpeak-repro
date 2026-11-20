"""Declare HF scientific operations without importing the model stack in the parent."""

from dataclasses import dataclass

import provider_core.scientific as sdk
from provider_core.contribution_errors import ScientificRejection

from .hf_binding import HfRunnerInput
from .product_decode import HF_DECODE_POLICY
from .scientific_state import PreparedNmrpeakInput, dispose_prepared_input


@dataclass(frozen=True, slots=True)
class PreparationReport:
    """Tokenizer token count before special tokens and padding are added."""

    token_count: int


@dataclass(frozen=True, slots=True)
class GeneratedCandidates:
    """Complete ordered raw strings; public report construction belongs to service."""

    smiles: tuple[str, ...]


class HfContribution(sdk.Contribution):
    """Own one persistent HF stack and consume encoded preparations once."""

    prepared_type = sdk.StateType(value_type=PreparedNmrpeakInput)
    prepared = prepared_type.output(dispose=dispose_prepared_input)
    candidate = prepared_type.input(use=sdk.StateUse.CONSUME)

    def __init__(self, *, checkpoint_ref: str) -> None:
        super().__init__()
        self.checkpoint_ref = checkpoint_ref
        self.stack = None
        self.runtime = None

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        """Retain the empty stack before verification or loading can fail."""

        from families.nmrpeak.checkpoint_file import open_verified_checkpoint
        from families.nmrpeak.runner_runtime import LoadedNmrpeakStack
        from models.nmrpeak_hf_v1.runner.runtime import HF_TOKENIZER_MODE, NmrpeakHfRuntime

        self.stack = LoadedNmrpeakStack(None, None, None, HF_DECODE_POLICY)
        self.runtime = NmrpeakHfRuntime(self.stack)
        with open_verified_checkpoint(self.checkpoint_ref) as checkpoint:
            self.stack.load(checkpoint, tokenizer_mode=HF_TOKENIZER_MODE)

    def close(self) -> None:
        if self.stack is not None:
            self.stack.close()
        self.runtime = None

    @sdk.operation(state_outputs=(prepared,))
    def prepare(self, *, model_input: HfRunnerInput) -> sdk.ScientificReturn[PreparationReport]:
        """Keep encoded input in child custody; only token-limit refusals are correctable."""

        from families.nmrpeak.runner_runtime import NmrpeakRuntimeInputRejected
        from .runner_protocol import RunnerRejectionReason

        try:
            prepared = self.runtime.prepare(model_input)
        except NmrpeakRuntimeInputRejected as error:
            if error.reason is RunnerRejectionReason.TOKEN_LIMIT_EXCEEDED:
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


def construct_hf(*, startup: dict) -> HfContribution:
    """Construct the installed child contribution; SDK initialization loads its model."""

    return HfContribution(checkpoint_ref=startup["checkpoint_ref"])
