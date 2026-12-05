"""Own model resources and scientific operations common to HF and CHF."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from provider_core.startup_file import read_startup_file

import provider_core.scientific as sdk
from provider_core.contribution_errors import ScientificRejection

from .scientific_state import PreparedNmrpeakInput, dispose_prepared_input


@dataclass(frozen=True, slots=True)
class PreparationReport:
    """Tokenizer token count before special tokens and padding are added."""

    token_count: int


@dataclass(frozen=True, slots=True)
class GeneratedCandidates:
    """Ordered predictions and native artifact facts for the parent-owned report."""

    smiles: tuple[str, ...]
    checkpoint_ref: str
    image_input_ref: str


def image_input_ref() -> str:
    """Read the exact selected image identity supplied by deployment admission."""
    image_id = os.environ.get("NMRPEAK_IMAGE_ID", "")

    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        raise ValueError("Cannot identify the selected NMRPeak image: expected an inspected OCI image ID")

    return image_id


def checkpoint_ref():
    """Use this native image's original scientific release descriptor."""

    release = json.loads(
        read_startup_file(
            Path("/usr/local/share/nmrpeak/release.json"),
            maximum_bytes=65536,
        )
    )

    return release["checkpoint"]["sha256"]


def check_configuration():
    """Admit the selected native inputs before replacement, without loading a model."""
    from families.nmrpeak.checkpoint_file import open_verified_checkpoint

    image_input_ref()

    with open_verified_checkpoint(checkpoint_ref()):
        pass


class NmrpeakContribution(sdk.Contribution):
    """Share state custody and execution while concrete families compose their model."""

    prepared_type = sdk.StateType(value_type=PreparedNmrpeakInput)
    prepared = prepared_type.output(dispose=dispose_prepared_input)
    candidate = prepared_type.input(use=sdk.StateUse.CONSUME)

    def __init__(self, *, checkpoint_ref: str) -> None:
        super().__init__()
        self.checkpoint_ref = checkpoint_ref
        self.image_ref = image_input_ref()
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

        return GeneratedCandidates(
            smiles=tuple(self.runtime.generate(candidate)),
            checkpoint_ref=self.checkpoint_ref,
            image_input_ref=self.image_ref,
        )
