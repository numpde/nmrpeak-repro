"""Verify Peak's product and runner boundaries through the shared interpreter."""

from provider_core.diagnostic_reporting import ReportingSettings
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch
from provider_core.contribution_errors import ScientificRejection
from provider_core.interpreter import ProseService

from tests.fakes.interpreter_settings import configured_interpreter
from nmrpeak_provider.canonical_json import canonical_json_bytes
from nmrpeak_provider.product_input import InputRejected, InputRejectionReason, parse_job_input
from nmrpeak_provider.interpretation_capability import _value_schema_for
from nmrpeak_provider.interpreter import InterpreterUnavailable, InterpreterUnavailableReason
from tests.fakes.interpreter_settings import interpreter_policy
from nmrpeak_provider.lifecycle_lane import CHF_LIFECYCLE_LANE, HF_LIFECYCLE_LANE
from nmrpeak_provider.input_issue_message import render_candidate_token_rejection, render_source_issue
from tests.fakes.interpreter_values import HF_VALUE, VALUE, SOURCE
from tests.unit.test_shared_interpreter_adapter import Factory, reply


class ScriptedFactory(Factory):
    def __init__(self, name, *answers):
        super().__init__(name, None)
        self.answers = iter(answers)

    async def complete(self, messages, tools, **kwargs):
        self.answer = next(self.answers)

        return await super().complete(messages, tools, **kwargs)


class InputInterpreterTests(unittest.IsolatedAsyncioTestCase):
    async def test_configured_source_budget_controls_cooldown_and_rejects_before_model_use(self):
        for limit in (1, 32768):
            factory = Factory('model', None)
            policy = interpreter_policy(interpretation_timeout_seconds=30)
            policy['max_freeform_input_bytes'] = limit

            configured = configured_interpreter(
                (factory,),
                (SimpleNamespace(configuration_id='model', api_key='fixture-key'),),
                policy,
            )

            with patch.object(ProseService, 'retry_seconds', new_callable=PropertyMock, return_value=30):
                self.assertEqual(30, configured.prose_retry_seconds(b'x' * limit))
                self.assertEqual(0, configured.prose_retry_seconds(b'x' * (limit + 1)))

            session = configured.new_session(reporting=ReportingSettings())
            validate = AsyncMock()

            with self.assertRaises(InputRejected) as refused:
                await session.validate_freeform_input_async(
                    source=b'x' * (limit + 1),
                    lane=HF_LIFECYCLE_LANE,
                    validate_input=validate,
                    execution_attempt_ref='fixture-attempt',
                )

            self.assertEqual(limit, refused.exception.issue.maximum_bytes)
            self.assertIn(f'maximum_bytes={limit}', render_source_issue(refused.exception.issue, structured=False))
            validate.assert_not_awaited()
            self.assertEqual([], factory.requests)
            await session.retire()

    def test_cooldown_does_not_defer_structured_or_invalid_input(self):
        factory = Factory("model", None)

        configured = configured_interpreter(
            (factory,),
            (SimpleNamespace(configuration_id="model", api_key="credential"),),
            interpreter_policy(interpretation_timeout_seconds=30),
        )

        # The SDK owns the delay; this test exercises Peak's routing decision.
        with patch.object(ProseService, "retry_seconds", new_callable=PropertyMock, return_value=30):
            for source in (
                b"{}",
                b"[]",
                b' \t\r\n'
                b'{"broken"',
                b"",
                b"\xff",
                b"\x00source",
                b"\xef\xbb\xbfsource",
                b"x" * 16385,
                "source\u200btext".encode(),
            ):
                with self.subTest(source=source[:24]):
                    self.assertEqual(0, configured.prose_retry_seconds(source))

        self.assertEqual([], factory.requests)

    def test_cooldown_preserves_peak_unicode_prose_routing(self):
        factory = Factory("model", None)

        configured = configured_interpreter(
            (factory,),
            (SimpleNamespace(configuration_id="model", api_key="credential"),),
            interpreter_policy(interpretation_timeout_seconds=30),
        )

        with patch.object(ProseService, "retry_seconds", new_callable=PropertyMock, return_value=30):
            for source in (SOURCE, "\u00a0{}".encode()):
                with self.subTest(source=source[:24]):
                    self.assertEqual(30, configured.prose_retry_seconds(source))

        with patch.object(ProseService, "retry_seconds", new_callable=PropertyMock, return_value=0):
            self.assertEqual(0, configured.prose_retry_seconds(SOURCE))

        self.assertEqual([], factory.requests)

    async def run_interpreter(
        self,
        lane,
        factories,
        *,
        source=b"Molecular formula C2H6O and reported NMR peaks.",
        reject_once=False,
        validate=None,
        record_diagnostic=None,
    ):
        specs = tuple(
            SimpleNamespace(configuration_id=f"model-{i}", api_key=f"credential-{i}")
            for i in range(len(factories))
        )

        admitted = object()
        rejection = ScientificRejection("token_limit_exceeded", render_candidate_token_rejection())

        if validate is None:
            validate = AsyncMock(side_effect=[rejection, admitted] if reject_once else None, return_value=admitted)

        session = configured_interpreter(
            factories,
            specs,
            interpreter_policy(interpretation_timeout_seconds=30)
        ).new_session(reporting=ReportingSettings())

        try:
            result = await session.validate_freeform_input_async(
                source=source,
                lane=lane,
                validate_input=validate,
                execution_attempt_ref="attempt",
                record_diagnostic=record_diagnostic,
            )
        finally:
            await session.retire()
            await session.join()

        return (result, admitted, validate)

    async def test_hf_and_chf_candidates_pass_product_and_runner_admission(self):
        for (lane, value) in ((HF_LIFECYCLE_LANE, HF_VALUE), (CHF_LIFECYCLE_LANE, VALUE)):
            with self.subTest(lane=lane.offering):
                factory = ScriptedFactory("model", reply("submit_interpretation", {"value": value}))
                (result, admitted, validate) = await self.run_interpreter(lane, (factory,), source=SOURCE)

                self.assertIs(result, admitted)
                validate.assert_awaited_once()
                direct = lane.bind_runner_input(parse_job_input(canonical_json_bytes(value), lane.offering))

                self.assertEqual(validate.await_args.args[0], direct)

    async def test_invalid_candidate_can_be_repaired_without_skipping_product_parser(self):
        invalid = {**HF_VALUE, "model_input": {**HF_VALUE["model_input"], "formula": ""}}

        factory = ScriptedFactory(
            "model",
            reply("submit_interpretation", {"value": invalid}),
            reply("submit_interpretation", {"value": HF_VALUE}),
        )

        events = []

        (result, admitted, validate) = await self.run_interpreter(
            HF_LIFECYCLE_LANE,
            (factory,),
            record_diagnostic=events.append
        )

        self.assertIs(result, admitted)
        self.assertEqual(len(factory.requests), 2)
        validate.assert_awaited_once()
        (correction,) = events

        self.assertIn("failure_kind='correction'", correction)
        self.assertIn("failure_reason='correction_rejected'", correction)
        self.assertIn("failure_state='turn_1'", correction)
        self.assertNotIn("credential-0", correction)
        self.assertNotIn("formula", correction)

    async def test_runner_rejection_is_corrected_before_admission(self):
        factory = ScriptedFactory(
            "model",
            reply("submit_interpretation", {"value": HF_VALUE}),
            reply("submit_interpretation", {"value": HF_VALUE}),
        )

        (result, admitted, validate) = await self.run_interpreter(HF_LIFECYCLE_LANE, (factory,), reject_once=True)

        self.assertIs(result, admitted)
        self.assertEqual(validate.await_count, 2)

    async def test_unsupported_multiplicity_does_not_reach_runner(self):
        invalid = deepcopy(HF_VALUE)
        invalid["model_input"]["spectra"]["1H"]["peaks"][0]["multiplicity"] = "br s"
        factory = ScriptedFactory("model", *(reply("submit_interpretation", {"value": invalid}) for _ in range(3)))
        validate = AsyncMock()

        with self.assertRaises(InterpreterUnavailable) as caught:
            await self.run_interpreter(HF_LIFECYCLE_LANE, (factory,), validate=validate)

        self.assertIs(caught.exception.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)
        validate.assert_not_awaited()
        self.assertEqual(len(factory.requests), 3)

    async def test_report_hands_off_to_next_model(self):
        first = ScriptedFactory("first", reply("report_interpretation_problem", {"message": "Private claim."}))
        second = ScriptedFactory("second", reply("submit_interpretation", {"value": HF_VALUE}))
        (result, admitted, validate) = await self.run_interpreter(HF_LIFECYCLE_LANE, (first, second))

        self.assertIs(result, admitted)
        self.assertNotIn("Private claim.", str(second.requests))
        validate.assert_awaited_once()

    async def test_successor_reads_report_only_through_history_tool_and_new_session_is_clean(self):
        explanation = "The source does not state the proton integral."

        first = ScriptedFactory(
            "first",
            reply("report_interpretation_problem", {"message": explanation}),
            reply("submit_interpretation", {"value": HF_VALUE}),
        )

        successor = ScriptedFactory(
            "successor",
            reply("read_interpretation_records", {"records": [{"ref": "record-1"}]}),
            reply("submit_interpretation", {"value": HF_VALUE}),
        )

        configured = configured_interpreter(
            (first, successor),
            (
                SimpleNamespace(configuration_id="first", api_key="key-first"),
                SimpleNamespace(configuration_id="successor", api_key="key-successor"),
            ),
            interpreter_policy(interpretation_timeout_seconds=30),
        )

        session = configured.new_session(reporting=ReportingSettings())
        validate = AsyncMock(return_value=object())

        try:
            await session.validate_freeform_input_async(
                source=SOURCE,
                lane=HF_LIFECYCLE_LANE,
                validate_input=validate,
                execution_attempt_ref="attempt-one",
            )

            self.assertEqual(((1, explanation),), session.reported_input_problems)
            self.assertNotIn(explanation, str(successor.requests[0]))
            self.assertIn("unverified_interpretation_problem", str(successor.requests[0]))
            self.assertEqual(2, len(successor.requests))
            self.assertIn(explanation, str(successor.requests[1]))
        finally:
            await session.retire()
            await session.join()

        fresh_session = configured.new_session(reporting=ReportingSettings())

        try:
            await fresh_session.validate_freeform_input_async(
                source=SOURCE,
                lane=HF_LIFECYCLE_LANE,
                validate_input=AsyncMock(return_value=object()),
                execution_attempt_ref="attempt-two",
            )

            self.assertEqual(2, len(first.requests))
            self.assertNotIn(explanation, str(first.requests[1]))
        finally:
            await fresh_session.retire()
            await fresh_session.join()

    async def test_configured_key_is_not_retained_or_sent_to_successor(self):
        configured_key = "known-configured-key"
        explanation = f"A peak assignment is absent; {configured_key}"
        first = ScriptedFactory("first", reply("report_interpretation_problem", {"message": explanation}))

        successor = ScriptedFactory(
            "successor",
            reply("read_interpretation_records", {"records": [{"ref": "record-1"}]}),
            reply("submit_interpretation", {"value": HF_VALUE}),
        )

        configured = configured_interpreter(
            (first, successor),
            (
                SimpleNamespace(configuration_id="first", api_key=configured_key),
                SimpleNamespace(configuration_id="successor", api_key="key-successor"),
            ),
            interpreter_policy(interpretation_timeout_seconds=30),
        )

        session = configured.new_session(reporting=ReportingSettings())

        try:
            await session.validate_freeform_input_async(
                source=SOURCE,
                lane=HF_LIFECYCLE_LANE,
                validate_input=AsyncMock(return_value=object()),
                execution_attempt_ref="attempt-secret",
            )

            self.assertEqual(2, len(successor.requests))
            self.assertNotIn(configured_key, str(successor.requests[0]))
            self.assertNotIn(configured_key, str(successor.requests[1]))
            self.assertIn("unavailable", str(successor.requests[1]))
        finally:
            await session.retire()
            await session.join()

    async def test_all_reports_are_unavailable_not_verified_input_failure(self):
        first = ScriptedFactory("first", reply("report_interpretation_problem", {"message": "Cannot interpret."}))

        with self.assertRaises(InterpreterUnavailable) as caught:
            await self.run_interpreter(HF_LIFECYCLE_LANE, (first,))

        self.assertIs(caught.exception.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)

    async def test_credential_in_source_never_reaches_model(self):
        factory = ScriptedFactory("first", reply("submit_interpretation", {"value": HF_VALUE}))

        with self.assertRaises(InterpreterUnavailable) as caught:
            await self.run_interpreter(HF_LIFECYCLE_LANE, (factory,), source=b"credential-0")

        self.assertIs(caught.exception.reason, InterpreterUnavailableReason.INPUT_REJECTED)
        self.assertEqual(factory.requests, [])

    def test_multiplicity_schema_does_not_force_source_substitution(self) -> None:
        schema = _value_schema_for(HF_LIFECYCLE_LANE)
        peak = schema["properties"]["model_input"]["properties"]["spectra"]["properties"]["1H"]
        multiplicity = peak["properties"]["peaks"]["items"]["properties"]["multiplicity"]

        self.assertEqual("string", multiplicity["type"])
        self.assertNotIn("enum", multiplicity)
        self.assertIn("multiplicity", peak["properties"]["peaks"]["items"]["required"])

    def test_missing_and_nonliteral_multiplicity_still_require_source_clarification(self) -> None:
        for (lane, value) in ((HF_LIFECYCLE_LANE, HF_VALUE), (CHF_LIFECYCLE_LANE, VALUE)):
            for multiplicity in (None, "null", "unspecified"):
                with self.subTest(offering=lane.offering, multiplicity=multiplicity):
                    candidate = deepcopy(value)
                    candidate["model_input"]["spectra"]["1H"]["peaks"][0]["multiplicity"] = multiplicity

                    with self.assertRaises(InputRejected) as caught:
                        parse_job_input(canonical_json_bytes(candidate), lane.offering)

                    self.assertIs(InputRejectionReason.UNSUPPORTED_MULTIPLICITY, caught.exception.issue.reason)

            candidate = deepcopy(value)

            del candidate["model_input"]["spectra"]["1H"]["peaks"][0]["multiplicity"]

            with self.assertRaises(InputRejected) as caught:
                parse_job_input(canonical_json_bytes(candidate), lane.offering)

            self.assertIs(InputRejectionReason.INVALID_STRUCTURE, caught.exception.issue.reason)
