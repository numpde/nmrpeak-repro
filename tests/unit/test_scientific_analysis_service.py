"""Exercise the service adapter against real SDK ownership, without checkpoints."""

import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from provider_core.analysis import AnalysisFailure, AnalysisOutcomeUnresolved, AnalysisSuccess
from provider_core.hosting import CleanupObservation, Failure, Outcome, ResultConsumption, settle_cleanup

from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.canonical_json import canonical_json_bytes
from nmrpeak_provider.product_result import canonical_result_bytes
from tests.fakes.interpreter_values import HF_VALUE, VALUE
from tests.fakes.scientific_service import scientific_lane
from tests.unit.test_analysis_session import admission, interpreter, phase_reporter


class ScientificAnalysisServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_encoding_after_science_preserves_known_completion_without_recalculation(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane(
            "hf", generate_seconds=0.05, close_seconds=0.1, markers=("block_encoding",),
        ))
        owner = NmrpeakAnalysisSession(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        try:
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            outcome = await asyncio.wait_for(owner.execute(prepared, report_condition=phase_reporter()), 2)
            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual(outcome.code, "result_reporting_failed")
            self.assertIn("calculation completed", outcome.message)
            self.assertEqual(json.loads(outcome.evidence.content)["science"]["outcome"], "succeeded")
            self.assertIs(owner._observation.outcome, Outcome.SUCCEEDED)
            self.assertFalse(owner._observation.finished)
            self.assertTrue((witness / "encoding_entered").exists())
            self.assertTrue(offering.retirement_requested)
            self.assertIs(type(offering.withdrawal_cause), TimeoutError)
            self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])
        finally:
            (witness / "release_encoding").touch()
            await owner.retire()

    async def test_live_blocked_calculation_escalates_original_allocation_after_stop_grace(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane(
            "hf", generate_seconds=0.05, close_seconds=0.1, markers=("block_generate",),
        ))
        owner = NmrpeakAnalysisSession(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        try:
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            started = time.monotonic()
            with self.assertRaises(AnalysisOutcomeUnresolved) as caught:
                await asyncio.wait_for(owner.execute(prepared, report_condition=phase_reporter()), 2)
            self.assertLess(time.monotonic() - started, 2)
            self.assertIs(offering.withdrawal_cause, caught.exception)
            self.assertTrue(offering.retirement_requested)
            self.assertTrue(owner._observation.stop_requested)
            self.assertFalse(owner._observation.finished)
            self.assertEqual(len(owner._submissions), 2)
            self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])
        finally:
            # The wait has already escalated; releasing fixture science permits
            # its original retirement to finish without a second calculation.
            (witness / "release_generate").touch()
            await owner.retire()
        self.assertTrue(offering.retirement_confirmed)

    async def test_overdue_result_release_retires_allocation_and_keeps_original_failure(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
        owner = NmrpeakAnalysisSession(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
        outcome = await owner.execute(prepared, report_condition=phase_reporter())
        self.assertIsInstance(outcome, AnalysisSuccess)
        consumer = owner._consumers[-1]
        original_release = consumer.operation.release_result
        original_retire = offering.request_retirement
        released = asyncio.Event()
        failure = OSError("Original result release confirmation failed")

        async def observe(*, after, wait_seconds):
            if after is None and not released.is_set():
                return CleanupObservation(1, False, True, ())
            await released.wait()
            return CleanupObservation(2, False, True, (Failure("cleanup", failure),))

        def release(result):
            original_release(result)
            return SimpleNamespace(observe=observe)

        def retire():
            released.set()
            return original_retire()

        consumer.operation.release_result = Mock(side_effect=release)
        offering.request_retirement = Mock(side_effect=retire)
        retiring = asyncio.create_task(owner.retire())
        try:
            await asyncio.wait_for(released.wait(), 1)
        finally:
            released.set()
            with self.assertRaises(BaseExceptionGroup) as caught:
                await retiring
        self.assertIs(caught.exception.exceptions[0], failure)
        consumer.operation.release_result.assert_called_once_with(consumer.result)
        self.assertTrue(offering.retirement_requested)
        self.assertFalse(offering.available)
        self.assertIs(type(offering.withdrawal_cause), TimeoutError)
        self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])
        self.assertEqual(len(owner._submissions), 2)

    async def test_overdue_preparation_release_retires_without_returning_usable_input(self):
        for release_fails in (False, True):
            configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
            owner = NmrpeakAnalysisSession(configured, offering, interpreter())
            acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
            retired = asyncio.Event()
            failure = OSError("Original preparation release failed")
            original_receive, original_retire = owner._receive, offering.request_retirement

            def retire():
                retired.set()
                return original_retire()

            async def receive(*arguments):
                consumer = await original_receive(*arguments)
                original_release = consumer.operation.release_result

                def release(result):
                    original = original_release(result)

                    async def observe(*, after, wait_seconds):
                        if after is None and not retired.is_set():
                            return CleanupObservation(1, False, True, ())
                        await retired.wait()
                        await settle_cleanup(original)
                        failures = (Failure("cleanup", failure),) if release_fails else ()
                        return CleanupObservation(2, not release_fails, True, failures)

                    return SimpleNamespace(observe=observe)

                consumer.operation.release_result = Mock(side_effect=release)
                return consumer

            owner._receive = receive
            owner._scientific_failure = Mock(wraps=owner._scientific_failure)
            offering.request_retirement = Mock(side_effect=retire)
            try:
                outcome = await asyncio.wait_for(owner.prepare(
                    acknowledged, instructions, report_condition=phase_reporter(),
                ), 2)
                self.assertIsInstance(outcome, AnalysisFailure)
                self.assertEqual(outcome.code, "result_reporting_failed")
                self.assertIn("Generation did not start", outcome.message)
                self.assertTrue(retired.is_set())
                self.assertFalse(offering.available)
                if release_fails:
                    evidence = json.loads(outcome.evidence.content)
                    self.assertIs(owner._scientific_failure.call_args.kwargs["cause"], failure)
                    self.assertEqual(evidence["reporting_failure"]["exception_type"], "OSError")
                    self.assertEqual(evidence["science"]["outcome"], "succeeded")
                self.assertFalse((witness / "generated").exists())
                self.assertEqual(len(owner._submissions), 1)
                consumer = owner._consumers[-1]
                consumer.operation.release_result.assert_called_once_with(consumer.result)
            finally:
                retired.set()
                await owner.retire()

    async def test_retirement_joins_original_receiver_before_release_or_close(self):
        for receiver_fails in (False, True):
            configured, offering, _, _ = await self.enterAsyncContext(scientific_lane("hf"))
            owner = NmrpeakAnalysisSession(configured, offering, interpreter())
            acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            await owner.execute(prepared, report_condition=phase_reporter())
            earlier = owner._consumers[-1]
            entered, released = asyncio.Event(), asyncio.Event()
            failure = OSError("Original receiver failed after cancellation")
            received = []

            async def receive(payload):
                received.append(payload)
                entered.set()
                await released.wait()
                if receiver_fails:
                    raise failure

            consumer = ResultConsumption(operation=earlier.operation, result=earlier.result, receive=receive)
            owner._consumers[-1] = consumer
            consumer.operation.release_result = Mock(wraps=consumer.operation.release_result)
            owner._analysis.close = Mock(wraps=owner._analysis.close)
            accepting = asyncio.create_task(consumer.wait_for_acceptance())
            retiring = None
            try:
                await asyncio.wait_for(entered.wait(), 1)
                accepting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await accepting
                retiring = asyncio.create_task(owner.retire())
                await asyncio.sleep(0.01)
                consumer.operation.release_result.assert_not_called()
                owner._analysis.close.assert_not_called()
                self.assertFalse(offering.retirement_requested)
                retiring.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await retiring
            finally:
                released.set()
                await asyncio.gather(accepting, return_exceptions=True)
                if retiring is not None:
                    await asyncio.gather(retiring, return_exceptions=True)
                if receiver_fails:
                    with self.assertRaises(BaseExceptionGroup) as caught:
                        await owner.retire()
                    self.assertIs(caught.exception.exceptions[0], failure)
                else:
                    await owner.retire()
            self.assertEqual(len(received), 1)
            if receiver_fails:
                consumer.operation.release_result.assert_not_called()
            else:
                consumer.operation.release_result.assert_called_once_with(consumer.result)
            self.assertTrue(owner._analysis.close.called)

    async def test_empty_raw_hypotheses_are_delivered_without_filtering_or_placeholders(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
        (witness / "empty_result").touch()
        owner = NmrpeakAnalysisSession(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        try:
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            outcome = await owner.execute(prepared, report_condition=phase_reporter())
            self.assertIsInstance(outcome, AnalysisSuccess)
            self.assertEqual(json.loads(outcome.content)["candidates"], [
                {"generated_smiles": ""}, {"generated_smiles": "CCO"}, {"generated_smiles": ""},
            ])
        finally:
            await owner.retire()

    async def test_both_service_routes_reuse_sdk_model_and_own_complete_report_before_release(self):
        for name, document in (("hf", HF_VALUE), ("chf", VALUE)):
            with self.subTest(name=name):
                configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane(name))
                for _ in range(2):
                    owner = NmrpeakAnalysisSession(configured, offering, interpreter())
                    acknowledged, instructions = admission(configured, canonical_json_bytes(document))
                    try:
                        prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
                        outcome = await owner.execute(prepared, report_condition=phase_reporter())
                        self.assertIsInstance(outcome, AnalysisSuccess)
                        self.assertEqual(outcome.content, canonical_result_bytes(["CCO"], configured.result_facts))
                        self.assertIsNone(owner._consumers[-1].release)
                    finally:
                        await owner.retire()
                    self.assertTrue(offering.available)
                self.assertEqual((witness / "loads").read_text().splitlines(), ["loaded"])
                self.assertEqual((witness / "generated").read_text().splitlines(), ["generated", "generated"])

    async def test_complete_but_invalid_scientific_report_is_reporting_failure_without_recalculation(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
        (witness / "invalid_result").touch()
        owner = NmrpeakAnalysisSession(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        try:
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            outcome = await owner.execute(prepared, report_condition=phase_reporter())
            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual(outcome.code, "result_reporting_failed")
            self.assertIn("calculation completed", outcome.message)
            self.assertNotIn("\x00", outcome.message)
            self.assertFalse(offering.available)
            self.assertIsNone(owner._consumers[-1].release)
        finally:
            await owner.retire()
        self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])
