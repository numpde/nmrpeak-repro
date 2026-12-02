"""Prove HF tokenizer admission remains separate from model execution."""

from __future__ import annotations

from families.nmrpeak.runner_runtime import (
    MAXIMUM_TOKENIZED_INPUT_LENGTH,
    NmrpeakRuntimeInputRejected,
    TokenizerMode,
)
from nmrpeak_provider.input_rejection import (
    NmrpeakInputRejectionReason,
    input_rejection_diagnostic,
)
from models.nmrpeak_hf_v1.runner.runtime import HF_TOKENIZER_MODE, NmrpeakHfRuntime
from nmrpeak_provider.hf_binding import HfRunnerInput
from nmrpeak_provider.nmrpeak_binding import RunnerProtonPeak
import unittest


MODEL_INPUT = HfRunnerInput(
    "C2H6O",
    (RunnerProtonPeak("1.25", 3, "t", ("7.1",)),),
)


class HfRuntimeTests(unittest.TestCase):
    def test_generation_uses_the_encoded_preparation_without_tokenizing_again(self) -> None:
        stack = RecordingStack(tokens=("formula", "proton"))
        runtime = NmrpeakHfRuntime(stack)

        prepared = runtime.prepare(MODEL_INPUT)
        stack.tokens = ("different",)
        self.assertEqual(runtime.generate(prepared), ["CCO"])

        self.assertEqual(prepared.token_count, 2)
        self.assertEqual(len(stack.documents), 1)
        self.assertEqual(stack.encoded, [("formula", "proton")])
        self.assertEqual(stack.generated, [stack.source])

    def test_validation_admits_254_tokens_without_executing_the_model(self) -> None:
        stack = RecordingStack(tokens=("token",) * 254)
        runtime = NmrpeakHfRuntime(stack)

        runtime.prepare(MODEL_INPUT)

        self.assertEqual(
            stack.documents,
            [
                {
                    "h_nmr_peaks": [
                        {
                            "category": "t",
                            "centroid": 1.25,
                            "j_values": "7.1_",
                            "nH": 3,
                        }
                    ],
                    "molecular_formula": "C2H6O",
                }
            ],
        )
        self.assertEqual(stack.generated, [])

    def test_validation_rejects_empty_and_over_limit_token_inputs(self) -> None:
        for token_count in (0, 255, 512):
            with self.subTest(token_count=token_count):
                runtime = NmrpeakHfRuntime(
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

    def test_token_limit_diagnostic_matches_runtime_limit(self) -> None:
        self.assertEqual(MAXIMUM_TOKENIZED_INPUT_LENGTH, 254)
        self.assertIn(
            str(MAXIMUM_TOKENIZED_INPUT_LENGTH),
            input_rejection_diagnostic(NmrpeakInputRejectionReason.TOKEN_LIMIT_EXCEEDED, 512),
        )

    def test_hf_owns_the_pinned_proton_and_formula_tokenizer_mode(self) -> None:
        self.assertEqual(
            TokenizerMode(
                use_cnmr=False,
                use_hnmr=True,
                use_h_nh=True,
                use_h_jvalue=True,
                use_h_category=True,
                use_formula=True,
            ),
            HF_TOKENIZER_MODE,
        )


class RecordingStack:
    def __init__(self, *, tokens: tuple[str, ...]) -> None:
        self.tokens = tokens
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
        return ["CCO"]


if __name__ == "__main__":
    unittest.main()
