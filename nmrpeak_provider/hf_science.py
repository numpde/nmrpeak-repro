"""Declare HF scientific operations without importing the model stack in the parent."""

import provider_core.scientific as sdk

from .hf_binding import HfRunnerInput
from .nmrpeak_science import NmrpeakContribution, PreparationReport, checkpoint_ref
from .product_decode import HF_DECODE_POLICY


class HfContribution(NmrpeakContribution):
    """Own one persistent HF stack and consume encoded preparations once."""

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        """Retain the empty stack before verification or loading can fail."""

        from families.nmrpeak.checkpoint_file import open_verified_checkpoint
        from families.nmrpeak.runner_runtime import LoadedNmrpeakStack
        from models.nmrpeak_hf_v1.runner.runtime import HF_TOKENIZER_MODE, NmrpeakHfRuntime

        self.stack = LoadedNmrpeakStack(None, None, None, HF_DECODE_POLICY)
        self.runtime = NmrpeakHfRuntime(self.stack)
        with open_verified_checkpoint(self.checkpoint_ref) as checkpoint:
            self.stack.load(checkpoint, tokenizer_mode=HF_TOKENIZER_MODE)

    @sdk.operation(state_outputs=(NmrpeakContribution.prepared,))
    def prepare(self, *, model_input: HfRunnerInput) -> sdk.ScientificReturn[PreparationReport]:
        """Prepare formula and proton observations with the loaded HF model."""

        return self._prepare(model_input)


def construct_hf(*, startup: dict) -> HfContribution:
    """Construct the installed child contribution; SDK initialization loads its model."""

    return HfContribution(checkpoint_ref=checkpoint_ref())
