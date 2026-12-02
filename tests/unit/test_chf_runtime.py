"""Prove CHF tokenizer admission remains separate from model execution."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest

from families.nmrpeak.runner_runtime import NmrpeakRuntimeInputRejected
from nmrpeak_provider.input_rejection import NmrpeakInputRejectionReason
from nmrpeak_provider.chf_binding import (
    ChfRunnerCarbonPeak,
    ChfRunnerInput,
)
from nmrpeak_provider.nmrpeak_binding import RunnerProtonPeak


_RUNTIME_PATH = (
    Path(__file__).resolve().parents[2]
    / "models/nmrpeak_chf_v1/runner/runtime.py"
)
_SPEC = importlib.util.spec_from_file_location(
    "models.nmrpeak_chf_v1.runner.runtime",
    _RUNTIME_PATH,
)
assert _SPEC is not None and _SPEC.loader is not None
runtime_module = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runtime_module)

MODEL_INPUT = ChfRunnerInput(
    "C2H6O",
    (RunnerProtonPeak("1.25", 3, "t", ("7.1",)),),
    (
        ChfRunnerCarbonPeak("70.4"),
        ChfRunnerCarbonPeak("70.4"),
    ),
)


class ChfRuntimeTests(unittest.TestCase):
    def test_generation_uses_the_encoded_preparation_without_tokenizing_again(self) -> None:
        stack = RecordingStack(tokens=("formula", "proton", "carbon"))
        runtime = runtime_module.NmrpeakChfRuntime(stack)

        prepared = runtime.prepare(MODEL_INPUT)
        stack.tokens = ("different",)
        self.assertEqual(runtime.generate(prepared), ["CCO"])

        self.assertEqual(prepared.token_count, 3)
        self.assertEqual(len(stack.documents), 1)
        self.assertEqual(stack.encoded, [("formula", "proton", "carbon")])
        self.assertEqual(stack.generated, [stack.source])

    def test_validation_admits_254_tokens_without_executing_the_model(self) -> None:
        stack = RecordingStack(tokens=("token",) * 254)
        runtime = runtime_module.NmrpeakChfRuntime(stack)

        runtime.prepare(MODEL_INPUT)

        self.assertEqual(len(stack.documents), 1)
        self.assertEqual(stack.generated, [])

    def test_validation_rejects_empty_and_over_limit_token_inputs(self) -> None:
        for token_count in (0, 255, 512):
            with self.subTest(token_count=token_count):
                runtime = runtime_module.NmrpeakChfRuntime(
                    RecordingStack(tokens=("token",) * token_count)
                )
                with self.assertRaises(NmrpeakRuntimeInputRejected) as raised:
                    runtime.prepare(MODEL_INPUT)
                self.assertIs(
                    raised.exception.reason,
                    NmrpeakInputRejectionReason.TOKENIZER_EMPTY_OUTPUT
                    if token_count == 0 else NmrpeakInputRejectionReason.TOKEN_LIMIT_EXCEEDED,
                )
                self.assertEqual(
                    raised.exception.token_count,
                    token_count if token_count else None,
                )


class RecordingStack:
    def __init__(
        self,
        *,
        tokens: tuple[str, ...],
        candidates: list[str] | None = None,
    ) -> None:
        self.tokens = tokens
        self.candidates = ["CCO"] if candidates is None else candidates
        self.documents: list[dict[str, object]] = []
        self.encoded: list[tuple[str, ...]] = []
        self.source = object()
        self.generated: list[object] = []

    def tokenize(self, document: dict[str, object]) -> tuple[str, ...]:
        self.documents.append(document)
        return self.tokens

    def encode(self, tokens: tuple[str, ...]) -> object:
        self.encoded.append(tokens)
        return self.source

    def generate(self, source_tokens: object) -> list[str]:
        self.generated.append(source_tokens)
        return self.candidates


if __name__ == "__main__":
    unittest.main()
