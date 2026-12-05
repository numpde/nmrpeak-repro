"""Exercise both real declarations' shared state ports with a small scientific stack."""

from io import BytesIO
import os
import unittest
import weakref
from unittest.mock import Mock, patch

from provider_core.contribution import NoInput
from provider_core.contribution_errors import ScientificRejection
from provider_core.embedded_host import InProcessExecutionHost
from provider_core.hosting import NotAdmitted, OperationPolicy, settle_cleanup
from provider_core.submission import Submission
from provider_core.scientific import AssetAccess, NoAssets

from families.nmrpeak.runner_runtime import NmrpeakRuntime, NmrpeakRuntimeInputRejected
from nmrpeak_provider.hf_binding import HfRunnerInput
from nmrpeak_provider.hf_science import HfContribution
from nmrpeak_provider.chf_binding import ChfRunnerInput, ChfRunnerCarbonPeak
from nmrpeak_provider.chf_science import ChfContribution
from nmrpeak_provider.nmrpeak_science import NmrpeakContribution, GeneratedCandidates, PreparationReport
from nmrpeak_provider.input_rejection import NmrpeakInputRejectionReason
from tests.unit.test_nmrpeak_runner_runtime import FakeLoadModules


class EncodedSource:
    pass


class Stack:
    def __init__(self):
        self.tokenizations = 0
        self.generations = []

    def tokenize(self, document):
        self.tokenizations += 1

        return ("one",) * (512 if document["molecular_formula"] == "OVER" else 1)

    def encode(self, tokens):
        source = EncodedSource()
        self.source = weakref.ref(source)
        self.source_id = id(source)

        return source

    def generate(self, source):
        self.generations.append(id(source))

        return ["C", "invalid candidate", "C"]


class NmrpeakScienceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        identity = patch.dict(os.environ, {"NMRPEAK_IMAGE_ID": "sha256:" + "5" * 64})

        identity.start()
        self.addCleanup(identity.stop)

    def test_failed_initialization_remains_owned_by_the_contribution(self):
        contribution = HfContribution(checkpoint_ref="verified descriptor supplied by fixture")
        modules = FakeLoadModules()
        fault = RuntimeError("checkpoint deserialization failed")
        modules.modules["torch"].load = Mock(side_effect=fault)
        model = weakref.ref(modules.model)

        with (
            patch.dict("sys.modules", modules.modules),
            patch(
                "families.nmrpeak.checkpoint_file.open_verified_checkpoint",
                return_value=BytesIO(b"checkpoint"),
            ),
            self.assertRaises(RuntimeError) as caught,
        ):
            contribution.initialize(assets=NoAssets())

        self.assertIs(caught.exception, fault)
        modules.model = None

        self.assertIsNotNone(model())
        contribution.close()
        self.assertIsNone(model())
        self.assertIsNone(contribution.runtime)

    async def call(self, analysis, hosted, method, *, scientific_input, states):
        call = hosted.call(method=method)

        submission = Submission.from_call(
            analysis_executor=analysis,
            call_binding=call,
            scientific_input=scientific_input,
            states=states,
            reservation_ref=analysis.reservation(allocation=hosted.allocation),
            operation_policy=OperationPolicy(
                queue_stop_request_seconds=5,
                execution_stop_request_seconds=5,
                cleanup_overdue_flag_seconds=5,
                reject_encoded_input_over_bytes=65536,
                reject_encoded_result_over_bytes=65536,
            ),
        )

        operation = submission.submit()

        if isinstance(operation, NotAdmitted):
            return operation

        observation = await submission.wait()
        result = observation.require_result()
        value = call.decode_result(await operation.read_result(result))

        await settle_cleanup(operation.release_result(result))
        state = None

        if call.description.state_outputs:
            state = await NmrpeakContribution.prepared.reference(call, operation)

        return (value, state)

    async def test_sdk_consumes_exact_encoded_source_and_preserves_raw_candidates(self):
        await self.exercise_state_ports(HfContribution, HfRunnerInput("C", ()))

    async def test_chf_uses_the_same_consumption_and_disposal_boundary(self):
        await self.exercise_state_ports(ChfContribution, ChfRunnerInput("C", (), (ChfRunnerCarbonPeak("58.1"),)))

    async def exercise_state_ports(self, contribution_type, model_input):
        contribution = contribution_type(checkpoint_ref="sha256:" + "4" * 64)
        stack = Stack()

        def initialize(owner, *, assets: AssetAccess) -> None:
            owner.runtime = NmrpeakRuntime(stack, lambda value: {"molecular_formula": value.molecular_formula})

        async with InProcessExecutionHost(
            input_bytes=65536,
            result_bytes=65536,
            state_values=2,
            progress_records=1,
            initialization_seconds=5,
            retirement_seconds=5,
        ) as host:
            with patch.object(contribution_type, "initialize", initialize):
                hosted = host.adopt(contribution=contribution, requirements=frozenset())

                await host.initialize(allocation=hosted.allocation)

            analysis = host.open_analysis(allocations=frozenset({hosted.allocation}))

            try:
                (report, prepared) = await self.call(
                    analysis,
                    hosted,
                    contribution_type.prepare,
                    scientific_input=model_input,
                    states={},
                )

                self.assertEqual(report, PreparationReport(token_count=1))
                self.assertIsNotNone(stack.source())

                (result, _) = await self.call(
                    analysis,
                    hosted,
                    contribution_type.generate,
                    scientific_input=NoInput(),
                    states={NmrpeakContribution.candidate: prepared},
                )

                self.assertEqual(
                    result,
                    GeneratedCandidates(("C", "invalid candidate", "C"), "sha256:" + "4" * 64, "sha256:" + "5" * 64),
                )

                self.assertEqual(stack.generations, [stack.source_id])
                self.assertEqual(stack.tokenizations, 1)

                refused = await self.call(
                    analysis,
                    hosted,
                    contribution_type.generate,
                    scientific_input=NoInput(),
                    states={NmrpeakContribution.candidate: prepared},
                )

                self.assertIsInstance(refused, NotAdmitted)
                self.assertEqual(len(stack.generations), 1)
            finally:
                await settle_cleanup(analysis.close())

            self.assertIsNone(stack.source())

            abandoned = host.open_analysis(allocations=frozenset({hosted.allocation}))

            try:
                await self.call(
                    abandoned,
                    hosted,
                    contribution_type.prepare,
                    scientific_input=model_input,
                    states={},
                )

                self.assertIsNotNone(stack.source())
            finally:
                await settle_cleanup(abandoned.close())

            self.assertIsNone(stack.source())
            self.assertEqual(len(stack.generations), 1)

    def test_only_token_limit_is_a_correctable_scientific_rejection(self):
        contribution = HfContribution(checkpoint_ref="unused")
        stack = Stack()
        contribution.runtime = NmrpeakRuntime(stack, lambda value: {"molecular_formula": value.molecular_formula})

        with self.assertRaises(ScientificRejection) as caught:
            contribution.prepare(model_input=HfRunnerInput("OVER", ()))

        self.assertEqual(caught.exception.code, "token_limit_exceeded")
        self.assertEqual(stack.generations, [])

        for reason in (
            NmrpeakInputRejectionReason.TOKENIZER_EMPTY_OUTPUT,
            NmrpeakInputRejectionReason.DICTIONARY_TOKEN_MISSING,
        ):
            with self.subTest(reason=reason):
                fault = NmrpeakRuntimeInputRejected(reason)

                with patch.object(contribution.runtime, "prepare", side_effect=fault):
                    with self.assertRaises(NmrpeakRuntimeInputRejected) as caught:
                        contribution.prepare(model_input=HfRunnerInput("C", ()))

                self.assertIs(caught.exception, fault)
