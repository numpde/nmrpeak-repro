"""Load and execute the model stack shared by the fixed NMRPeak runners."""

from __future__ import annotations

from argparse import Namespace
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Protocol

from nmrpeak_provider.canonical_json import JsonValue
from nmrpeak_provider.product_decode import DecodePolicy
from nmrpeak_provider.runner_protocol import (
    MAXIMUM_TOKENIZED_INPUT_LENGTH,
    RunnerRejectionReason,
    runner_rejection_diagnostic,
)


DICTIONARY_PATH = Path("/opt/nmrpeak/dict/bart/total_dict.txt")
BART_CONFIG_PATH = Path("/opt/nmrpeak/bart-base/config.json")


@dataclass(frozen=True, slots=True)
class TokenizerMode:
    """The spectrum fields consumed by one pinned NMRPeak checkpoint lane."""

    use_cnmr: bool
    use_hnmr: bool
    use_h_nh: bool
    use_h_jvalue: bool
    use_h_category: bool
    use_formula: bool


class NmrpeakRuntimeInputRejected(ValueError):
    """The loaded tokenizer deterministically rejects one complete input."""

    def __init__(
        self, reason: RunnerRejectionReason, token_count: int | None = None
    ) -> None:
        if type(reason) is not RunnerRejectionReason:
            raise TypeError("NMRPeak runtime rejection requires a closed reason")
        self.reason = reason
        self.token_count = token_count
        super().__init__(runner_rejection_diagnostic(reason, token_count))


class NmrpeakInferenceStack(Protocol):
    """The pinned tokenizer and loaded model behavior used by one runtime."""

    def tokenize(self, document: dict[str, object]) -> tuple[str, ...]: ...

    def encode(self, tokens: tuple[str, ...]) -> object: ...

    def generate(self, source_tokens: object) -> JsonValue: ...


@dataclass(slots=True)
class PreparedNmrpeakInput:
    """Child-local encoded source, including special tokens and model padding."""

    token_count: int
    source_tokens: object


class NmrpeakRuntime:
    """Validate with the real tokenizer before entering model execution."""

    def __init__(
        self,
        stack: NmrpeakInferenceStack,
        materialize: Callable[[object], dict[str, object]],
    ) -> None:
        self._stack = stack
        self._materialize = materialize

    def prepare(self, model_input: object) -> PreparedNmrpeakInput:
        tokens = self._stack.tokenize(self._materialize(model_input))
        if not tokens:
            raise NmrpeakRuntimeInputRejected(
                RunnerRejectionReason.TOKENIZER_EMPTY_OUTPUT
            )
        if len(tokens) > MAXIMUM_TOKENIZED_INPUT_LENGTH:
            raise NmrpeakRuntimeInputRejected(
                RunnerRejectionReason.TOKEN_LIMIT_EXCEEDED, len(tokens)
            )

        return PreparedNmrpeakInput(len(tokens), self._stack.encode(tokens))

    def generate(self, prepared: PreparedNmrpeakInput) -> JsonValue:
        return self._stack.generate(prepared.source_tokens)


class LoadedNmrpeakStack:
    """Own the family tokenizer and model calls for one protocol request."""

    def __init__(
        self,
        tokenizer: object,
        dictionary: object,
        model: object,
        decode_policy: DecodePolicy,
        *,
        device: str = "cpu",
    ) -> None:
        self._tokenizer = tokenizer
        self._dictionary = dictionary
        self._model = model
        self._decode_policy = decode_policy
        if device not in {"cpu", "cuda"}:
            raise ValueError(f"Cannot select NMRPeak device {device!r}; choose cpu or cuda")
        self._device = device

    def tokenize(self, document: dict[str, object]) -> tuple[str, ...]:
        tokens = self._tokenizer.tokenize_item(document)
        model_tokens = tuple(str(token) for token in tokens)
        if any(token not in self._dictionary for token in model_tokens):
            raise NmrpeakRuntimeInputRejected(
                RunnerRejectionReason.DICTIONARY_TOKEN_MISSING
            )
        return model_tokens

    def encode(self, tokens: tuple[str, ...]) -> object:
        import torch
        from unicore.data import data_utils

        token_ids = torch.from_numpy(self._dictionary.vec_index(tokens)).long()
        source = torch.cat(
            (
                torch.tensor([self._dictionary.bos()]),
                token_ids,
                torch.tensor([self._dictionary.eos()]),
            )
        )
        source = data_utils.collate_tokens(
            [source],
            self._dictionary.pad(),
            left_pad=False,
            pad_to_multiple=8,
        )
        if self._device == "cuda":
            source = source.to("cuda:0")
        return source

    def generate(self, source_tokens: object) -> JsonValue:
        sample = {"spec": {"src_tokens": source_tokens}}
        generated, _scores, _targets = self._model.generate_(
            sample,
            max_len=self._decode_policy.maximum_generated_tokens,
            beam_size=self._decode_policy.beam_size,
            temperature=float(self._decode_policy.temperature),
            use_beam_search=True,
        )
        return ["".join(sequence) for sequence in generated[0]]


def load_nmrpeak_runtime(
    checkpoint: BinaryIO,
    *,
    tokenizer_mode: TokenizerMode,
    decode_policy: DecodePolicy,
    materialize: Callable[[object], dict[str, object]],
    dictionary_path: Path = DICTIONARY_PATH,
    bart_config_path: Path = BART_CONFIG_PATH,
    device: str = "cpu",
) -> NmrpeakRuntime:
    """Load a verified checkpoint on the explicitly selected execution device."""

    if device not in {"cpu", "cuda"}:
        raise ValueError(f"Cannot load NMRPeak on {device!r}; choose cpu or cuda")

    import torch
    from nmrpeak.data import TokenizedNmrDataset
    from nmrpeak.models.spec_trans_mol import SpecTransMolModel
    from transformers import BartConfig
    from unicore.data import Dictionary

    configuration = BartConfig.from_json_file(str(bart_config_path))
    arguments = Namespace(
        arch="spec_trans_mol_bart_base",
        configuration=configuration,
        seed=decode_policy.seed,
        share_embedding=True,
        shift_length=2795,
    )
    spec_dictionary = Dictionary.load(str(dictionary_path))
    mol_dictionary = Dictionary.load(str(dictionary_path))
    spec_dictionary.add_symbol("[MASK]", is_special=True)
    mol_dictionary.add_symbol("[MASK]", is_special=True)
    model = SpecTransMolModel(arguments, spec_dictionary, mol_dictionary)
    checkpoint_state = torch.load(
        checkpoint,
        map_location="cpu",
        weights_only=False,
    )
    model.load_state_dict(checkpoint_state["model"], strict=True)
    if device == "cpu":
        model.cpu()
    else:
        if not torch.cuda.is_available():
            raise RuntimeError("Cannot load NMRPeak on CUDA; PyTorch reports no available GPU")
        model.to("cuda:0")
    model.eval()
    if any(parameter.device.type != device for parameter in model.parameters()) or any(
        buffer.device.type != device for buffer in model.buffers()
    ):
        raise RuntimeError(f"Loaded NMRPeak model has tensors outside the selected {device} device")
    tokenizer = TokenizedNmrDataset(
        (),
        use_cnmr=tokenizer_mode.use_cnmr,
        use_hnmr=tokenizer_mode.use_hnmr,
        use_h_nh=tokenizer_mode.use_h_nh,
        use_h_jvalue=tokenizer_mode.use_h_jvalue,
        use_h_category=tokenizer_mode.use_h_category,
        use_range_shift=False,
        use_formula=tokenizer_mode.use_formula,
        use_spec_end_token=True,
    )
    return NmrpeakRuntime(
        LoadedNmrpeakStack(tokenizer, spec_dictionary, model, decode_policy, device=device),
        materialize,
    )
