"""Declare CHF scientific operations without importing the model stack in the parent."""

import provider_core.scientific as sdk

from .chf_binding import ChfRunnerInput
from .nmrpeak_science import NmrpeakContribution, PreparationReport, checkpoint_ref
from .product_decode import CHF_DECODE_POLICY


class ChfContribution(NmrpeakContribution):
    """Own one persistent CHF stack with its formula, proton and carbon inputs."""

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        """Retain the empty stack before verification or loading can fail."""

        from families.nmrpeak.checkpoint_file import open_verified_checkpoint
        from families.nmrpeak.runner_runtime import LoadedNmrpeakStack
        from models.nmrpeak_chf_v1.runner.runtime import CHF_TOKENIZER_MODE, NmrpeakChfRuntime

        self.stack = LoadedNmrpeakStack(None, None, None, CHF_DECODE_POLICY)
        self.runtime = NmrpeakChfRuntime(self.stack)
        with open_verified_checkpoint(self.checkpoint_ref) as checkpoint:
            self.stack.load(checkpoint, tokenizer_mode=CHF_TOKENIZER_MODE)

    @sdk.operation(state_outputs=(NmrpeakContribution.prepared,))
    def prepare(self, *, model_input: ChfRunnerInput) -> sdk.ScientificReturn[PreparationReport]:
        """Prepare formula, proton and carbon observations with the loaded CHF model."""

        return self._prepare(model_input)


def construct_chf(*, startup: dict) -> ChfContribution:
    """Construct the installed child contribution; SDK initialization loads its model."""

    return ChfContribution(checkpoint_ref=checkpoint_ref())
