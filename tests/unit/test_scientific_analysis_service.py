"""Exercise the service adapter against real SDK ownership, without checkpoints."""

import asyncio
import errno
import json
import os
import signal
import time
import unittest
from types import SimpleNamespace
from hashlib import sha256
from unittest.mock import patch

from provider_core.analysis import AnalysisFailure, AnalysisOutcomeUnresolved, AnalysisSuccess
from provider_core.attempt_record import MAX_EVIDENCE_BYTES
from provider_core.hosting import CleanupObservation, Failure, Outcome, ResultConsumption, ResultState, settle_cleanup

from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.canonical_json import canonical_json_bytes
from nmrpeak_provider.nmrpeak_science import GeneratedCandidates, NmrpeakContribution
from nmrpeak_provider.product_result import (
    MAX_CANDIDATES, MAX_GENERATED_BYTES, RunnerResultRejected,
    RunnerResultRejectionReason, canonical_result_bytes,
)
from tests.fakes.interpreter_values import HF_VALUE, VALUE
from tests.fakes.scientific_service import scientific_lane
from tests.unit.test_analysis_session import admission, interpreter, phase_reporter, session


class ScientificAnalysisServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_remote_diagnostics_keep_completed_science_within_evidence_budget(self):
        for name, document in (("hf", HF_VALUE), ("chf", VALUE)):
            with self.subTest(family=name):
                async with scientific_lane(name, markers=("large_encoding_failure",)) as (configured, offering, witness, _):
                    sensitive_text = "NMRPeak-fixture-diagnostic-secret"
                    (witness / "large_encoding_failure").write_text(sensitive_text)
                    translator = interpreter()
                    translator.diagnostic_secrets = (sensitive_text,)
                    owner = session(configured, offering, translator)
                    acknowledged, instructions = admission(configured, canonical_json_bytes(document))
                    try:
                        prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
                        outcome = await asyncio.wait_for(owner.execute(prepared, report_condition=phase_reporter()), 5)
                        self.assertIsInstance(outcome, AnalysisFailure)
                        self.assertEqual(outcome.code, "result_reporting_failed")
                        self.assertLessEqual(len(outcome.evidence.content), MAX_EVIDENCE_BYTES)
                        self.assertNotIn(sensitive_text, outcome.evidence.content.decode())
                        self.assertIn("[redacted]", outcome.evidence.content.decode())
                        evidence = json.loads(outcome.evidence.content)
                        self.assertEqual(evidence["science"]["outcome"], "succeeded")
                        self.assertEqual(evidence["science"]["result_state"], ResultState.ENCODING_FAILED.value)
                        projected = evidence["science"]["failures"][0]
                        self.assertEqual(projected["exception_type"], "ExceptionGroup")
                        self.assertTrue(any(member["relationship"] == "group member"
                                            and member["failure"]["exception_type"] == "RuntimeError"
                                            for member in projected["relationships"]))
                        self.assertNotIn("scientific_report_sha256", evidence)
                        self.assertFalse(offering.available)
                        print(json.dumps({"large_remote_failure": name, "protected_bytes": len(outcome.evidence.content),
                                          "limit": MAX_EVIDENCE_BYTES, "science": evidence["science"]["outcome"]}), flush=True)
                    finally:
                        await owner.retire()
                    await offering.retire()
                    self.assertEqual((witness / "closed").read_text().splitlines(), ["closed"])
                    self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])

    async def test_result_size_boundaries_preserve_completion_and_never_repeat_science(self):
        for name, document in (("hf", HF_VALUE), ("chf", VALUE)):
            for boundary in ("public_escape_expansion", "sdk_exact_limit", "sdk_one_over"):
                with self.subTest(family=name, boundary=boundary):
                    async with scientific_lane(name) as (configured, offering, witness, _):
                        call = offering.call(NmrpeakContribution.generate)
                        limit = offering.operation_policy("running").reject_encoded_result_over_bytes
                        if boundary == "public_escape_expansion":
                            candidates = ["\\" * MAX_GENERATED_BYTES] * MAX_CANDIDATES
                        else:
                            overhead = len(call.encode_result(GeneratedCandidates(("",), "sha256:" + "4" * 64, "sha256:" + "5" * 64)))
                            candidates = ["C" * (limit - overhead + (boundary == "sdk_one_over"))]
                        payload = call.encode_result(GeneratedCandidates(tuple(candidates), "sha256:" + "4" * 64, "sha256:" + "5" * 64))
                        (witness / "generated_result.json").write_text(json.dumps(candidates))
                        owner = session(configured, offering, interpreter())
                        acknowledged, instructions = admission(configured, canonical_json_bytes(document))
                        try:
                            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
                            outcome = await asyncio.wait_for(owner.execute(prepared, report_condition=phase_reporter()), 5)
                            self.assertIsInstance(outcome, AnalysisFailure)
                            self.assertEqual(outcome.code, "result_reporting_failed")
                            evidence = json.loads(outcome.evidence.content)
                            self.assertEqual(evidence["science"]["outcome"], "succeeded")
                            if boundary == "public_escape_expansion":
                                self.assertIsInstance(offering.withdrawal_cause, RunnerResultRejected)
                                self.assertIs(offering.withdrawal_cause.reason, RunnerResultRejectionReason.RESULT_TOO_LARGE)
                            if boundary == "sdk_one_over":
                                self.assertEqual(len(payload), limit + 1)
                                self.assertEqual(evidence["science"]["result_state"], ResultState.ENCODING_FAILED.value)
                                self.assertNotIn("scientific_report_sha256", evidence)
                                self.assertEqual(evidence["science"]["failures"][0]["exception_type"], "ValueError")
                            else:
                                self.assertLessEqual(len(payload), limit)
                                if boundary == "sdk_exact_limit":
                                    self.assertEqual(len(payload), limit)
                                self.assertEqual(evidence["science"]["result_state"], ResultState.AVAILABLE.value)
                                self.assertEqual(evidence["scientific_report_sha256"], "sha256:" + sha256(payload).hexdigest())
                            self.assertFalse(offering.available)
                            print(json.dumps({"payload_boundary": boundary, "family": name,
                                              "encoded_bytes": len(payload), "limit": limit,
                                              "science": evidence["science"]["outcome"],
                                              "result_state": evidence["science"]["result_state"]}), flush=True)
                        finally:
                            await owner.retire()
                        self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])

    async def test_stalled_encoding_after_science_preserves_known_completion_without_recalculation(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane(
            "hf", generate_seconds=0.05, close_seconds=0.1, markers=("block_encoding",),
        ))
        owner = session(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        try:
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            outcome = await asyncio.wait_for(owner.execute(prepared, report_condition=phase_reporter()), 2)
            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual(outcome.code, "result_reporting_failed")
            self.assertIn("calculation completed", outcome.message)
            self.assertEqual(json.loads(outcome.evidence.content)["science"]["outcome"], "succeeded")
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
        owner = session(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        try:
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            started = time.monotonic()
            with self.assertRaises(AnalysisOutcomeUnresolved) as caught:
                await asyncio.wait_for(owner.execute(prepared, report_condition=phase_reporter()), 2)
            self.assertLess(time.monotonic() - started, 2)
            self.assertIs(offering.withdrawal_cause, caught.exception)
            self.assertTrue(offering.retirement_requested)
            self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])
        finally:
            # The wait has already escalated; releasing fixture science permits
            # its original retirement to finish without a second calculation.
            (witness / "release_generate").touch()
            await owner.retire()
        self.assertTrue(offering.retirement_confirmed)

    async def test_lost_process_reply_after_success_preserves_known_completion_without_recalculation(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane(
            "hf", generate_seconds=30, markers=("block_encoding",),
        ))
        owner = session(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
        executing = asyncio.create_task(owner.execute(prepared, report_condition=phase_reporter()))
        descriptor = None
        try:
            async with asyncio.timeout(2):
                while (not (witness / "encoding_entered").exists() or owner._observation is None
                       or owner._observation.outcome is not Outcome.SUCCEEDED):
                    await asyncio.sleep(0.005)
            descriptor = os.pidfd_open(offering.host.process_id)
            signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
            outcome = await asyncio.wait_for(asyncio.shield(executing), 4)
            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual(outcome.code, "result_reporting_failed")
            self.assertEqual(json.loads(outcome.evidence.content)["science"]["outcome"], "succeeded")
            self.assertFalse(offering.available)
            self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])
        finally:
            (witness / "release_encoding").touch()
            if descriptor is not None:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                finally:
                    os.close(descriptor)
            await asyncio.gather(executing, return_exceptions=True)
            await owner.retire()

    async def test_overdue_result_release_retires_allocation_and_keeps_original_failure(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
        owner = session(configured, offering, interpreter())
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

        consumer.operation.release_result = release
        offering.request_retirement = retire
        retiring = asyncio.create_task(owner.retire())
        try:
            await asyncio.wait_for(released.wait(), 1)
        finally:
            released.set()
            await retiring
        owner._report_failure.assert_called_once()
        self.assertIs(owner._report_failure.call_args.args[0].exceptions[0], failure)
        self.assertTrue(offering.retirement_requested)
        self.assertTrue(offering.retirement_confirmed)
        self.assertFalse(offering.available)
        self.assertIs(type(offering.withdrawal_cause), TimeoutError)
        self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])

    async def test_overdue_preparation_release_retires_without_returning_usable_input(self):
        for release_fails in (False, True):
            configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
            owner = session(configured, offering, interpreter())
            acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
            failure = OSError(errno.EIO, "Original preparation release failed")
            original_receive = owner._receive

            async def receive(*arguments):
                consumer = await original_receive(*arguments)
                original_release = consumer.operation.release_result

                def release(result):
                    original = original_release(result)

                    async def observe(*, after, wait_seconds):
                        if after is None and not offering.retirement_requested:
                            return CleanupObservation(1, False, True, ())
                        await settle_cleanup(original)
                        failures = (Failure("cleanup", failure),) if release_fails else ()
                        return CleanupObservation(2, not release_fails, True, failures)

                    return SimpleNamespace(observe=observe)

                consumer.operation.release_result = release
                return consumer

            owner._receive = receive
            try:
                outcome = await asyncio.wait_for(owner.prepare(
                    acknowledged, instructions, report_condition=phase_reporter(),
                ), 2)
                self.assertIsInstance(outcome, AnalysisFailure)
                self.assertEqual(outcome.code, "result_reporting_failed")
                self.assertIn("Generation did not start", outcome.message)
                self.assertTrue(offering.retirement_requested)
                self.assertFalse(offering.available)
                evidence = json.loads(outcome.evidence.content)
                self.assertEqual(evidence["science"]["outcome"], "succeeded")
                if release_fails:
                    self.assertEqual(evidence["reporting_failure"]["errno"], errno.EIO)
                self.assertFalse((witness / "generated").exists())
            finally:
                await owner.retire()

    async def test_retirement_keeps_report_readable_until_original_receiver_finishes(self):
        for receiver_fails in (False, True):
            configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
            owner = session(configured, offering, interpreter())
            acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            entered, released = asyncio.Event(), asyncio.Event()
            failure = OSError("Original receiver failed after cancellation")
            consumer = None

            def hold_receiver(**arguments):
                nonlocal consumer
                receive = arguments.pop("receive")

                async def accept(payload):
                    entered.set()
                    await released.wait()
                    if receiver_fails:
                        raise failure
                    await receive(payload)

                consumer = ResultConsumption(**arguments, receive=accept)
                return consumer

            with patch("nmrpeak_provider.analysis_session.ResultConsumption", side_effect=hold_receiver):
                executing = asyncio.create_task(owner.execute(prepared, report_condition=phase_reporter()))
                retiring = None
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    executing.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await executing
                    retiring = asyncio.create_task(owner.retire())
                    await asyncio.sleep(0.01)
                    # This real read fails if retirement released the result or
                    # closed its analysis while the receiver still needed it.
                    await asyncio.wait_for(consumer.operation.read_result(consumer.result), 1)
                    self.assertFalse(retiring.done())
                    retiring.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await retiring
                finally:
                    released.set()
                    await asyncio.gather(executing, return_exceptions=True)
                    if retiring is not None:
                        await asyncio.gather(retiring, return_exceptions=True)
                    await owner.retire()
                    if receiver_fails:
                        owner._report_failure.assert_called_once()
                        self.assertIs(owner._report_failure.call_args.args[0].exceptions[0], failure)
                        self.assertTrue(offering.retirement_confirmed)
            with self.assertRaises(ValueError):
                await consumer.operation.read_result(consumer.result)
            self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])

    async def test_empty_raw_hypotheses_are_delivered_without_filtering_or_placeholders(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
        (witness / "empty_result").touch()
        owner = session(configured, offering, interpreter())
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
                    owner = session(configured, offering, interpreter())
                    acknowledged, instructions = admission(configured, canonical_json_bytes(document))
                    try:
                        prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
                        outcome = await owner.execute(prepared, report_condition=phase_reporter())
                        self.assertIsInstance(outcome, AnalysisSuccess)
                        self.assertEqual(outcome.content, canonical_result_bytes(["CCO"], configured.result_facts))
                    finally:
                        await owner.retire()
                    self.assertTrue(offering.available)
                self.assertEqual((witness / "loads").read_text().splitlines(), ["loaded"])
                self.assertEqual((witness / "generated").read_text().splitlines(), ["generated", "generated"])

    async def test_complete_but_invalid_scientific_report_is_reporting_failure_without_recalculation(self):
        configured, offering, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
        (witness / "invalid_result").touch()
        owner = session(configured, offering, interpreter())
        acknowledged, instructions = admission(configured, canonical_json_bytes(HF_VALUE))
        try:
            prepared = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
            outcome = await owner.execute(prepared, report_condition=phase_reporter())
            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual(outcome.code, "result_reporting_failed")
            self.assertIn("calculation completed", outcome.message)
            self.assertNotIn("\x00", outcome.message)
            self.assertFalse(offering.available)
        finally:
            await owner.retire()
        self.assertEqual((witness / "generated").read_text().splitlines(), ["generated"])
