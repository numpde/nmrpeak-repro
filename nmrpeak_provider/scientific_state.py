"""Child-local model input retained between scientific preparation and generation."""

from dataclasses import dataclass


@dataclass(slots=True)
class PreparedNmrpeakInput:
    """Encoded source including special tokens, padding and device placement."""

    token_count: int
    source_tokens: object


def dispose_prepared_input(prepared: PreparedNmrpeakInput) -> None:
    """Release the encoded source when SDK state ownership ends."""

    prepared.source_tokens = None
