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
    """Retain loaded components, including those acquired before a load fails."""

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
        self._mol_dictionary = None
        self._decode_policy = decode_policy
        if device not in {"cpu", "cuda"}:
            raise ValueError(f"Cannot select NMRPeak device {device!r}; choose cpu or cuda")
        self._device = device

    def load(
        self,
        checkpoint: BinaryIO,
        *,
        tokenizer_mode: TokenizerMode,
        dictionary_path: Path = DICTIONARY_PATH,
        bart_config_path: Path = BART_CONFIG_PATH,
    ) -> None:
        """Populate an owned empty stack; retain the model before loading weights."""

        import torch
        from nmrpeak.data import TokenizedNmrDataset
        from nmrpeak.models.spec_trans_mol import SpecTransMolModel
        from transformers import BartConfig
        from unicore.data import Dictionary

        configuration = BartConfig.from_json_file(str(bart_config_path))
        arguments = Namespace(
            arch="spec_trans_mol_bart_base",
            configuration=configuration,
            seed=self._decode_policy.seed,
            share_embedding=True,
            shift_length=2795,
        )
        self._dictionary = Dictionary.load(str(dictionary_path))
        self._mol_dictionary = Dictionary.load(str(dictionary_path))
        self._dictionary.add_symbol("[MASK]", is_special=True)
        self._mol_dictionary.add_symbol("[MASK]", is_special=True)
        self._model = SpecTransMolModel(arguments, self._dictionary, self._mol_dictionary)
        self._model.load_state_dict(
            torch.load(checkpoint, map_location="cpu", weights_only=False)["model"],
            strict=True,
        )
        if self._device == "cpu":
            self._model.cpu()
        else:
            if not torch.cuda.is_available():
                raise RuntimeError("Cannot load NMRPeak on CUDA; PyTorch reports no available GPU")
            self._model.to("cuda:0")
        self._model.eval()
        if any(parameter.device.type != self._device for parameter in self._model.parameters()) or any(
            buffer.device.type != self._device for buffer in self._model.buffers()
        ):
            raise RuntimeError(f"Loaded NMRPeak model has tensors outside the selected {self._device} device")
        self._tokenizer = TokenizedNmrDataset(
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

    def close(self) -> None:
        """Drop this owner's component references after work and states settle.

        PyTorch has no model close operation. This releases owned references;
        it does not claim allocator caches or references in failure evidence vanish.
        """

        self._tokenizer = None
        self._model = None
        self._dictionary = None
        self._mol_dictionary = None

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

    stack = LoadedNmrpeakStack(None, None, None, decode_policy, device=device)
    stack.load(
        checkpoint,
        tokenizer_mode=tokenizer_mode,
        dictionary_path=dictionary_path,
        bart_config_path=bart_config_path,
    )
    return NmrpeakRuntime(stack, materialize)
