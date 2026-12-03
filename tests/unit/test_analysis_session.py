"""Qualify Attempt ownership and permission through installed SDK process hosting."""

from provider_core.diagnostic_reporting import DiagnosticSettings, ReportingSettings
import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
import unittest
import time
from unittest.mock import AsyncMock, Mock, patch

from nmr_diagnostics import Sensitivity, render
from provider_core.analysis import AnalysisFailure, AnalysisOutcomeUnresolved, AnalysisSuccess, PreparedAnalysis
from provider_core.attempt_record import RecoveryScope, StartPending, acknowledge_start
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.contribution_errors import ScientificRejection
from provider_core.interpreter import ModelWindowExpired
from provider_core.submission import Submission
from provider_core.validation.upstream.nmr.v1.attempt_response import AttemptAdmission
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, VerifiedJobInput

from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.canonical_json import canonical_json_bytes
from nmrpeak_provider.interpreter import InterpreterUnavailable, InterpreterUnavailableReason
from nmrpeak_provider.product_result import RESULT_SCHEMA_ID, canonical_result_bytes
from tests.fakes.scientific_service import scientific_lane
from tests.fakes.interpreter_values import HF_VALUE, VALUE

ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
ATTEMPT_KEY = "nmrpeak-provider.v1:" + "3" * 64


def calls(witness, phase):
    path = witness / phase

    return path.read_text().splitlines() if path.exists() else []


async def wait_for_call(witness, phase):
    async with asyncio.timeout(2):
        while not calls(witness, phase):
            await asyncio.sleep(0.005)


def admission(configured, raw):
    identity = FeedInputFacts(
        "job:selected",
        "nmr.job.specification.text.v1",
        "sha256:" + sha256(raw).hexdigest(),
        len(raw)
    )

    scope = RecoveryScope(
        "https://api.example.test",
        "provider:fixture",
        configured.result_facts.identity.runner_ref,
        "fixture-generation",
    )

    pending = StartPending(
        scope,
        configured.lane.offering.analysis_kind_ref,
        identity,
        start_body(identity.job_ref, ATTEMPT_KEY)
    )

    receipt = AttemptAdmission(
        ATTEMPT_REF,
        identity.job_ref,
        pending.analysis_kind_ref,
        scope.provider_ref,
        "in_progress",
        datetime.now(UTC),
        False,
    )

    return (acknowledge_start(pending, receipt), VerifiedJobInput(identity, raw))


def interpreter():
    configured = SimpleNamespace(
        diagnostic_secrets=(),
        validate_freeform_input_async=AsyncMock(),
        retire=AsyncMock(),
        join=AsyncMock()
    )

    configured.new_session = Mock(return_value=configured)
    configured.prose_retry_seconds = lambda _source: 0.0

    return configured


def session(configured, offering, translator, *, reporting=None):
    scope = RecoveryScope(
        "https://api.example.test",
        "provider:fixture",
        configured.result_facts.identity.runner_ref,
        "fixture-generation",
    )

    return NmrpeakAnalysisSession(
        offering,
        translator,
        scope,
        report_failure=Mock(),
        reporting=ReportingSettings() if reporting is None else reporting,
        diagnostic_secrets=translator.diagnostic_secrets,
    )


def phase_reporter(*args, **kwargs):
    reporter = AsyncMock(*args, **kwargs)
    reporter.require_execution = Mock()

    return reporter


class AnalysisSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_crash_boundary_forwards_the_attempt_snapshot_and_secrets(self):
        reporting = ReportingSettings(logging_level_name="WARNING")

        host = SimpleNamespace(
            native=object(),
            session=SimpleNamespace(original_exit=object()),
            observe_exit=AsyncMock(),
        )

        owner = NmrpeakAnalysisSession(
            SimpleNamespace(host=host, deadlines=SimpleNamespace(retire_seconds=4)),
            interpreter(),
            SimpleNamespace(generation_id="fixture-generation"),
            report_failure=Mock(),
            reporting=reporting,
            diagnostic_secrets=("fixture-secret",),
        )

        owner._acknowledged = SimpleNamespace(
            admission=SimpleNamespace(execution_attempt_ref=ATTEMPT_REF),
            start=SimpleNamespace(input=SimpleNamespace(input_fingerprint="fixture-fingerprint")),
        )

        owner._phase = "running"
        cause = RuntimeError("native observation failed")
        retained_crash = RuntimeError("observed crash")

        with patch(
            "nmrpeak_provider.analysis_session.ObservedWorkerCrash.from_session",
            return_value=retained_crash
        ) as observed:
            with self.assertRaises(RuntimeError) as raised:
                await owner._observe_worker_exit(cause)

        self.assertIs(retained_crash, raised.exception)
        self.assertIs(reporting, observed.call_args.kwargs["reporting"])
        self.assertEqual(("fixture-secret",), observed.call_args.kwargs["diagnostic_secrets"])
        self.assertIs(cause, observed.call_args.kwargs["cause"])

    async def test_attempt_snapshot_reaches_interpretation_and_real_science_without_late_load(self):
        (configured, offering, _witness, _) = await self.enterAsyncContext(scientific_lane("hf"))
        translator = interpreter()
        owner = session(configured, offering, translator)
        (acknowledged, instructions) = admission(configured, canonical_json_bytes(HF_VALUE))

        translator.new_session.assert_called_once_with(reporting=owner.reporting)

        try:
            with patch.object(ReportingSettings, "load", side_effect=OSError("operation source changed")) as load:
                await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
                self.assertIs(owner.reporting, owner._analysis.reporting)
                await owner.retire()

            load.assert_not_called()
        finally:
            await owner.retire()

    async def test_invalid_input_failure_keeps_operation_snapshot_without_late_load(self):
        (configured, offering, witness, _) = await self.enterAsyncContext(scientific_lane("hf"))
        owner = session(configured, offering, interpreter())
        (acknowledged, instructions) = admission(configured, b"{")

        try:
            with patch.object(ReportingSettings, "load", side_effect=OSError("operation source changed")) as load:
                failure = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

            load.assert_not_called()
            self.assertIsInstance(failure, AnalysisFailure)
            self.assertIs(owner.reporting, failure.reporting)
            self.assertEqual([], calls(witness, "prepared"))
        finally:
            await owner.retire()

    async def test_encoding_delay_cannot_renew_original_local_or_prose_start_deadline(self):
        for prose in (False, True):
            with self.subTest(prose=prose):
                (configured, offering, witness, model_input) = await self.enterAsyncContext(
                    scientific_lane(
                        "hf",
                        validate_seconds=0.02 if not prose else 5,
                    )
                )

                translator = interpreter()

                async def translate(**arguments):
                    return await arguments["validate_input"](model_input, start_not_after=time.monotonic() + 0.02)

                translator.validate_freeform_input_async.side_effect = translate
                owner = session(configured, offering, translator)
                raw = b"Interpret these peaks." if prose else canonical_json_bytes(HF_VALUE)
                (acknowledged, instructions) = admission(configured, raw)
                encode = Submission.from_call

                def delayed_encoding(**arguments):
                    time.sleep(0.04)

                    return encode(**arguments)

                try:
                    with patch("nmrpeak_provider.analysis_session.Submission.from_call", side_effect=delayed_encoding):
                        if prose:
                            with self.assertRaises(ModelWindowExpired):
                                await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
                        else:
                            outcome = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

                            self.assertIsInstance(outcome, AnalysisFailure)
                            self.assertEqual(outcome.code.value, "scientific_not_started")

                    self.assertEqual(calls(witness, "prepared"), [])
                    self.assertEqual(calls(witness, "generated"), [])
                finally:
                    await owner.retire()

                self.assertTrue(offering.available)

    async def test_mismatched_acknowledged_input_cannot_authorize_science(self):
        (configured, offering, witness, _) = await self.enterAsyncContext(scientific_lane("hf"))
        translator = interpreter()
        owner = session(configured, offering, translator)
        (acknowledged, _) = admission(configured, canonical_json_bytes(HF_VALUE))
        (_, foreign) = admission(configured, b"A different source.")

        try:
            with self.assertRaisesRegex(ValueError, "Attempt input, lane or generation differs"):
                await owner.prepare(acknowledged, foreign, report_condition=phase_reporter())

            self.assertEqual(calls(witness, "prepared"), [])
            translator.validate_freeform_input_async.assert_not_awaited()
        finally:
            await owner.retire()

    async def test_permission_is_checked_before_preparation_and_generation(self):
        for phase in ("preparing", "running"):
            with self.subTest(phase=phase):
                (configured, offering, witness, _) = await self.enterAsyncContext(scientific_lane("hf"))
                owner = session(configured, offering, interpreter())
                (acknowledged, instructions) = admission(configured, canonical_json_bytes(HF_VALUE))
                reporter = phase_reporter()
                failure = RuntimeError("Attempt permission withdrawn")

                try:
                    if phase == "running":
                        prepared = await owner.prepare(acknowledged, instructions, report_condition=reporter)

                    reporter.require_execution.side_effect = failure

                    with self.assertRaises(RuntimeError) as caught:
                        if phase == "preparing":
                            await owner.prepare(acknowledged, instructions, report_condition=reporter)
                        else:
                            await owner.execute(prepared, report_condition=reporter)

                    self.assertIs(caught.exception, failure)
                    self.assertEqual(calls(witness, "prepared"), [] if phase == "preparing" else ["prepared"])
                    self.assertEqual(calls(witness, "generated"), [])
                finally:
                    await owner.retire()

                self.assertTrue(offering.available)

    async def test_interpreter_callback_checks_permission_after_await(self):
        (configured, offering, witness, model_input) = await self.enterAsyncContext(scientific_lane("hf"))
        (translator, reporter) = (interpreter(), phase_reporter())
        failure = RuntimeError("Attempt permission withdrawn during interpretation")

        async def translate(**arguments):
            await asyncio.sleep(0)
            reporter.require_execution.side_effect = failure

            return await arguments["validate_input"](model_input)

        translator.validate_freeform_input_async.side_effect = translate
        owner = session(configured, offering, translator)
        (acknowledged, instructions) = admission(configured, b"Interpret these peaks.")

        try:
            with self.assertRaises(RuntimeError) as caught:
                await owner.prepare(acknowledged, instructions, report_condition=reporter)

            self.assertIs(caught.exception, failure)
            self.assertEqual(calls(witness, "prepared"), [])
        finally:
            await owner.retire()

    async def test_cancelled_waiter_preserves_original_operation_and_late_health_decision(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                markers = ("block_prepare", "fail_prepare") if failed else ("block_prepare",)

                (configured, offering, witness, _) = await self.enterAsyncContext(
                    scientific_lane("chf", markers=markers)
                )

                owner = session(configured, offering, interpreter())
                (acknowledged, instructions) = admission(configured, canonical_json_bytes(VALUE))

                waiter = asyncio.create_task(
                    owner.prepare(acknowledged, instructions, report_condition=phase_reporter())
                )

                try:
                    await wait_for_call(witness, "prepared")
                    waiter.cancel()

                    with self.assertRaises(asyncio.CancelledError):
                        await waiter

                    (witness / "release_prepare").touch()
                finally:
                    (witness / "release_prepare").touch()
                    await owner.retire()

                self.assertEqual(calls(witness, "prepared"), ["prepared"])
                self.assertEqual(calls(witness, "generated"), [])
                self.assertEqual(offering.available, not failed)

                if failed:
                    self.assertTrue(offering.retirement_confirmed)

    async def test_token_refusal_is_correctable_without_reloading_or_generating(self):
        for prose in (False, True):
            with self.subTest(prose=prose):
                (configured, offering, witness, model_input) = await self.enterAsyncContext(
                    scientific_lane("chf", rejected_validations=1)
                )

                translator = interpreter()
                unavailable = InterpreterUnavailable(InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED, ("fixture",))

                async def translate(**arguments):
                    with self.assertRaises(ScientificRejection) as caught:
                        await arguments["validate_input"](model_input)

                    self.assertEqual(caught.exception.code, "token_limit_exceeded")
                    raise unavailable

                translator.validate_freeform_input_async.side_effect = translate
                owner = session(configured, offering, translator)
                raw = b"Interpret these peaks." if prose else canonical_json_bytes(VALUE)
                (acknowledged, instructions) = admission(configured, raw)

                try:
                    if prose:
                        outcome = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

                        self.assertIsInstance(outcome, AnalysisFailure)
                        self.assertEqual("interpretation_failed", outcome.code.value)
                        diagnostic = render(outcome.error)

                        self.assertIn("InterpreterUnavailable", diagnostic)
                        self.assertIn("ScientificRejection", diagnostic)
                        translator.validate_freeform_input_async.assert_awaited_once()
                    else:
                        outcome = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

                        self.assertIsInstance(outcome, AnalysisFailure)
                        translator.validate_freeform_input_async.assert_not_awaited()
                finally:
                    await owner.retire()

                self.assertTrue(offering.available)
                self.assertEqual(calls(witness, "generated"), [])
                self.assertEqual(calls(witness, "loads"), ["loaded"])

    async def test_unavailable_interpreter_returns_failure_without_scientific_fallback(self):
        for reason in InterpreterUnavailableReason:
            with self.subTest(reason=reason):
                (configured, offering, witness, _) = await self.enterAsyncContext(scientific_lane("hf"))
                translator = interpreter()
                translator.diagnostic_secrets = ("private-credential",)
                cause = OSError(13, "Cannot read interpreter prompt: private-credential")
                unavailable = InterpreterUnavailable(reason, ("fixture",))
                unavailable.__cause__ = cause

                unavailable.add_note("safe context, private-credential")
                translator.validate_freeform_input_async.side_effect = unavailable
                reporting = ReportingSettings(
                    diagnostic_categories=DiagnosticSettings(
                        operator_categories=frozenset({
                            Sensitivity.PUBLIC, Sensitivity.INPUT, Sensitivity.OPERATOR, Sensitivity.EXTERNAL,
                        }),
                    ),
                )
                owner = session(configured, offering, translator, reporting=reporting)
                (acknowledged, instructions) = admission(configured, b"Interpret these peaks.")

                try:
                    outcome = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

                    self.assertIsInstance(outcome, AnalysisFailure)
                    self.assertEqual("interpretation_failed", outcome.code.value)
                    self.assertIs(owner.reporting, outcome.reporting)
                    self.assertEqual("InterpreterUnavailable", outcome.error.cause.error_type)
                    self.assertEqual("PermissionError", outcome.error.cause.cause.error_type)
                    self.assertIs(cause, unavailable.__cause__)
                    diagnostic = render(
                        outcome.error,
                        allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR, Sensitivity.EXTERNAL}),
                    )

                    self.assertIn("Cannot read interpreter prompt", diagnostic)
                    self.assertNotIn("private-credential", diagnostic)
                    self.assertNotIn(b"private-credential", outcome.evidence.content)
                    translator.validate_freeform_input_async.assert_awaited_once()
                    self.assertEqual(calls(witness, "prepared"), [])
                    self.assertEqual(calls(witness, "generated"), [])
                finally:
                    await owner.retire()

                self.assertTrue(offering.available)

    async def test_interpretation_cancellation_and_uncertainty_keep_original_control_flow(self):
        for failure in (asyncio.CancelledError(), AnalysisOutcomeUnresolved("Scientific settlement is unknown")):
            with self.subTest(failure=type(failure).__name__):
                (configured, offering, witness, _) = await self.enterAsyncContext(scientific_lane("hf"))
                translator = interpreter()
                translator.validate_freeform_input_async.side_effect = failure
                owner = session(configured, offering, translator)
                (acknowledged, instructions) = admission(configured, b"Interpret these peaks.")

                try:
                    with self.assertRaises(type(failure)) as caught:
                        await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

                    self.assertIs(failure, caught.exception)
                    self.assertEqual([], calls(witness, "prepared"))
                    self.assertEqual([], calls(witness, "generated"))
                finally:
                    await owner.retire()

    async def test_malformed_structured_source_cannot_fall_back_to_interpretation(self):
        (configured, offering, witness, _) = await self.enterAsyncContext(scientific_lane("chf"))
        translator = interpreter()
        owner = session(configured, offering, translator)
        (acknowledged, instructions) = admission(configured, b'{"model_input":')

        try:
            outcome = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

            self.assertIsInstance(outcome, AnalysisFailure)
            translator.validate_freeform_input_async.assert_not_awaited()
            self.assertEqual(calls(witness, "prepared"), [])
        finally:
            await owner.retire()

        self.assertTrue(offering.available)

    async def test_prose_uses_async_interpreter_preparation_and_same_generation(self):
        (configured, offering, witness, model_input) = await self.enterAsyncContext(scientific_lane("chf"))
        translator = interpreter()

        async def translate(**arguments):
            return await arguments["validate_input"](model_input)

        translator.validate_freeform_input_async.side_effect = translate
        owner = session(configured, offering, translator)
        (acknowledged, instructions) = admission(configured, b"Formula C2H6O. Interpret these NMR peaks.")

        try:
            handle = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

            self.assertIsInstance(handle, PreparedAnalysis)
            outcome = await owner.execute(handle, report_condition=phase_reporter())

            self.assertIsInstance(outcome, AnalysisSuccess)
            self.assertEqual(outcome.result.format, RESULT_SCHEMA_ID)
            self.assertEqual(outcome.result.content, canonical_result_bytes(["CCO"], configured.result_facts))
            translator.validate_freeform_input_async.assert_awaited_once()
        finally:
            await owner.retire()

        self.assertEqual(calls(witness, "prepared"), ["prepared"])
        self.assertEqual(calls(witness, "generated"), ["generated"])

    async def test_prepared_handle_is_consumed_once_and_foreign_handle_is_refused(self):
        (configured, offering, witness, _) = await self.enterAsyncContext(scientific_lane("chf"))
        owner = session(configured, offering, interpreter())
        (acknowledged, instructions) = admission(configured, canonical_json_bytes(VALUE))

        try:
            handle = await owner.prepare(acknowledged, instructions, report_condition=phase_reporter())

            with self.assertRaises(ValueError):
                await owner.execute(PreparedAnalysis(handle.identity), report_condition=phase_reporter())

            self.assertEqual(calls(witness, "generated"), [])
            await owner.execute(handle, report_condition=phase_reporter())

            with self.assertRaises(ValueError):
                await owner.execute(handle, report_condition=phase_reporter())

            self.assertEqual(calls(witness, "generated"), ["generated"])
        finally:
            await owner.retire()


class InterpretationRetirementTests(unittest.IsolatedAsyncioTestCase):
    async def test_original_cleanup_failure_is_reobserved_without_retry_and_join_is_independent(self):
        (configured, offering, _, _) = await self.enterAsyncContext(scientific_lane("hf"))
        translator = interpreter()
        failure = OSError("Original model connection did not retire")
        translator.retire.side_effect = failure
        owner = session(configured, offering, translator)

        for _ in range(2):
            with self.assertRaises(OSError) as caught:
                await owner.retire()

            self.assertIs(caught.exception, failure)

        translator.retire.assert_awaited_once()
        translator.join.assert_awaited_once()
        self.assertTrue(offering.available)

    async def test_cancelled_observer_does_not_restart_owned_interpreter_retirement(self):
        (configured, offering, _, _) = await self.enterAsyncContext(scientific_lane("hf"))
        translator = interpreter()
        (entered, release) = (asyncio.Event(), asyncio.Event())
        failure = asyncio.CancelledError()

        async def retire():
            entered.set()
            await release.wait()
            raise failure

        translator.retire.side_effect = retire
        owner = session(configured, offering, translator)
        observer = asyncio.create_task(owner.retire())

        await asyncio.wait_for(entered.wait(), 1)
        observer.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await observer

        release.set()

        for _ in range(2):
            with self.assertRaises(asyncio.CancelledError):
                await owner.retire()

        translator.retire.assert_awaited_once()
        translator.join.assert_awaited_once()

    async def test_independent_retire_and_join_failures_are_both_preserved(self):
        (configured, offering, _, _) = await self.enterAsyncContext(scientific_lane("hf"))
        translator = interpreter()
        (retired, joined) = (OSError("HTTP retirement"), OSError("HTTP task observation"))
        (translator.retire.side_effect, translator.join.side_effect) = (retired, joined)
        owner = session(configured, offering, translator)

        with self.assertRaises(BaseExceptionGroup) as caught:
            await owner.retire()

        self.assertEqual(caught.exception.exceptions, (retired, joined))
        translator.retire.assert_awaited_once()
        translator.join.assert_awaited_once()
