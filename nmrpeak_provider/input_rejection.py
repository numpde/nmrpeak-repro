"""NMRPeak token admission and stable rejection diagnostics."""

from enum import StrEnum

# The released SpecTransMolModel fixes its encoder at 256 positions. BOS/EOS
# consume two positions; the resulting 256-position input also fits pad-to-eight.
MAXIMUM_TOKENIZED_INPUT_LENGTH = 254
# Preserve the historical diagnostic count domain independently of transport.
MAXIMUM_REPORTED_TOKEN_COUNT = (1 << 63) - 1


class NmrpeakInputRejectionReason(StrEnum):
    """Closed causes of rejection before NMRPeak generation."""

    TOKEN_LIMIT_EXCEEDED = "token_limit_exceeded"
    TOKENIZER_EMPTY_OUTPUT = "tokenizer_empty_output"
    DICTIONARY_TOKEN_MISSING = "dictionary_token_missing"


INPUT_REJECTION_DIAGNOSTICS = {
    NmrpeakInputRejectionReason.TOKENIZER_EMPTY_OUTPUT:
        "The loaded tokenizer produced no model input tokens.",
    NmrpeakInputRejectionReason.DICTIONARY_TOKEN_MISSING:
        "The loaded model dictionary does not contain every token produced for this input.",
}


def input_rejection_diagnostic(
    reason: NmrpeakInputRejectionReason,
    token_count: int | None = None,
) -> str:
    """Render closed rejection facts; count is the pre-generation token length."""

    if type(reason) is not NmrpeakInputRejectionReason:
        raise ValueError("Runner rejection reason is invalid")
    if reason is NmrpeakInputRejectionReason.TOKEN_LIMIT_EXCEEDED:
        if (type(token_count) is not int or
                not MAXIMUM_TOKENIZED_INPUT_LENGTH < token_count <= MAXIMUM_REPORTED_TOKEN_COUNT):
            raise ValueError("Runner token count is invalid")
        return (
            f"The tokenizer produced {token_count} input tokens; this model "
            f"accepts at most {MAXIMUM_TOKENIZED_INPUT_LENGTH}."
        )
    if token_count is not None:
        raise ValueError("Runner drift rejection cannot carry a token count")
    return INPUT_REJECTION_DIAGNOSTICS[reason]

