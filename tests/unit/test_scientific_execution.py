"""Compose retained offerings with the installed SDK's real process owner.

The stack is checkpoint-free: these tests prove composition and ownership, not
scientific parity, production grants or actual service availability.
"""

from provider_core.diagnostic_reporting import ReportingSettings
from contextlib import contextmanager
from dataclasses import replace
import asyncio
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from provider_core.contribution import NoInput
from provider_core.diagnostics import failure_evidence
from provider_core.hosting import CapacityUnavailable, settle_cleanup
from provider_core.runner import LOCK_NAME
from provider_core.runner_session import RunnerStartupUnavailable
from provider_core.submission import Submission

from nmrpeak_provider.nmrpeak_science import GeneratedCandidates, NmrpeakContribution
from nmrpeak_provider.provider_config import RunnerDeadlines
from nmrpeak_provider.lifecycle_lane import HF_LIFECYCLE_LANE, CHF_LIFECYCLE_LANE
from nmrpeak_provider.scientific_execution import prepare_scientific_offering
from nmrpeak_provider.scientific_contract import HF_SCIENTIFIC_CONTRACT_ID, CHF_SCIENTIFIC_CONTRACT_ID
from nmrpeak_provider.hf_binding import HfRunnerInput
from nmrpeak_provider.chf_binding import ChfRunnerInput, ChfRunnerCarbonPeak
from nmrpeak_provider.nmrpeak_binding import RunnerProtonPeak
from nmrpeak_provider.product_result import HF_RESULT_IDENTITY, CHF_RESULT_IDENTITY, ProviderResultFacts
from tests.fakes.scientific_contribution import CheckpointFreeHf, CheckpointFreeChf, installed_sdk_receipt


DEADLINES = RunnerDeadlines(5, 5, 5, 5, 10, close_seconds=1)


def scientific_lane_contract(name):
    formula = "C2H6O"
    protons = (RunnerProtonPeak("1.25", 3, "t", ("7.1",)),)

    model_input = (
        HfRunnerInput(formula, protons)
        if name == "hf"
        else ChfRunnerInput(formula, protons, (ChfRunnerCarbonPeak("70.4"),))
    )

    facts = ProviderResultFacts(
        identity=HF_RESULT_IDENTITY if name == "hf" else CHF_RESULT_IDENTITY,
        runner_contract_id=HF_SCIENTIFIC_CONTRACT_ID if name == "hf" else CHF_SCIENTIFIC_CONTRACT_ID,
        checkpoint_ref="sha256:" + "4" * 64,
        image_input_ref="sha256:" + "5" * 64,
    )

    return (facts, model_input)


@contextmanager
def process_owner(name):
    (facts, model_input) = scientific_lane_contract(name)

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        endpoint = root / "session.sock"

        (root / LOCK_NAME).touch(mode=0o600)
        (scratch, status, witness) = ((root / part) for part in ("scratch", "status", "witness"))

        for path in (scratch, status, witness):
            path.mkdir(mode=0o700)

        with (root / "owner.log").open("wb") as log:
            owner = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "provider_core.runner",
                    "--role",
                    facts.identity.runner_ref,
                    "--socket",
                    str(endpoint),
                    "--scratch",
                    str(scratch),
                    "--status-directory",
                    str(status),
                    "--owner-session-lifetime",
                    "--startup-seconds",
                    "5",
                    "--terminate-seconds",
                    "0.1",
                    "--kill-seconds",
                    "0.1",
                    "--cleanup-seconds",
                    "1",
                    "--",
                    sys.executable,
                    "-m",
                    "provider_core.process_worker",
                ],
                env=dict(
                    os.environ,
                    NMRPEAK_FIXTURE_WITNESS=str(witness),
                    NMRPEAK_IMAGE_ID="sha256:" + "5" * 64,
                ),
                stdout=log,
                stderr=log,
            )

            try:
                yield (
                    endpoint,
                    scratch,
                    witness,
                    SimpleNamespace(
                        lane=HF_LIFECYCLE_LANE if facts.identity is HF_RESULT_IDENTITY else CHF_LIFECYCLE_LANE,
                        result_facts=facts,
                    ),
                    model_input,
                )
            finally:
                owner.send_signal(signal.SIGTERM)

                try:
                    owner.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    owner.kill()
                    owner.wait(timeout=5)
                    raise AssertionError("Fixture containment killed an unsettled native owner")


class ScientificOfferingTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, offering, analysis, method, *, scientific_input=NoInput(), states=None):
        call = offering.call(method)

        submission = Submission.from_call(
            analysis_executor=analysis,
            call_binding=call,
            scientific_input=scientific_input,
            states={} if states is None else states,
            reservation_ref=analysis.reservation(allocation=offering.hosted.allocation),
            operation_policy=offering.operation_policy("running"),
        )

        operation = submission.submit()
        observation = await submission.wait()
        result = observation.require_result()
        value = call.decode_result(await operation.read_result(result))

        state = (
            await NmrpeakContribution.prepared.reference(call, operation) if call.description.state_outputs else None
        )

        await settle_cleanup(operation.release_result(result))

        return (value, state)

    async def test_both_offerings_reuse_one_sdk_allocation_then_retire_without_replacement(self):
        for name in ("hf", "chf"):
            with self.subTest(name=name), process_owner(name) as (endpoint, scratch, witness, generation, model_input):
                offering = await prepare_scientific_offering(
                    str(endpoint),
                    generation.lane,
                    DEADLINES,
                    reporting=ReportingSettings()
                )

                offering.contribution_type = CheckpointFreeHf if name == "hf" else CheckpointFreeChf
                offering.constructor = "tests.fakes.scientific_contribution:construct_" + name

                self.assertFalse(offering.available)

                try:
                    await offering.start()
                    receipt = json.loads((witness / "sdk.json").read_text())

                    self.assertEqual(receipt, installed_sdk_receipt())
                    source_pin = (Path(__file__).parents[2] / "dependencies/provider-core-source.txt").read_text()
                    (expected,) = re.findall(r"--hash=sha256:([0-9a-f]{64})", source_pin)

                    self.assertEqual(receipt["direct_url"]["archive_info"]["hashes"]["sha256"], expected)
                    allocation = offering.hosted.allocation
                    process_id = offering.host.process_id

                    self.assertNotEqual(process_id, os.getpid())

                    for _ in range(2):
                        analysis = offering.open_analysis(reporting=ReportingSettings())

                        try:
                            (report, state) = await self.call(
                                offering,
                                analysis,
                                offering.contribution_type.prepare,
                                scientific_input=model_input,
                            )

                            self.assertEqual(report.token_count, 1)

                            (generated, _) = await self.call(
                                offering,
                                analysis,
                                NmrpeakContribution.generate,
                                states={NmrpeakContribution.candidate: state},
                            )

                            self.assertEqual(
                                generated,
                                GeneratedCandidates(("CCO",), "sha256:" + "4" * 64, "sha256:" + "5" * 64)
                            )
                        finally:
                            await settle_cleanup(analysis.close())

                        self.assertTrue(offering.available)
                        self.assertEqual(offering.hosted.allocation, allocation)
                        self.assertEqual(offering.host.process_id, process_id)

                    self.assertEqual((witness / "loads").read_text().splitlines(), ["loaded"])
                    (first, later) = (RuntimeError("first fault"), RuntimeError("later fault"))

                    offering.withdraw(first)
                    offering.withdraw(later)
                    self.assertIs(offering.withdrawal_cause, first)
                    self.assertFalse(offering.available)

                    with self.assertRaises(RuntimeError):
                        offering.open_analysis(reporting=ReportingSettings())
                finally:
                    await offering.retire()

                self.assertTrue(offering.retirement_requested)
                self.assertTrue(offering.retirement_confirmed)
                self.assertFalse(offering.available)
                self.assertEqual((witness / "closed").read_text().splitlines(), ["closed"])
                self.assertEqual(list(scratch.iterdir()), [])

                with self.assertRaises(CapacityUnavailable):
                    offering.host.open_analysis(allocations=frozenset({allocation}))

                await offering.retire()
                self.assertEqual((witness / "closed").read_text().splitlines(), ["closed"])

    async def test_failed_startup_closes_partial_stack_under_sdk_ownership(self):
        with process_owner("hf") as (endpoint, scratch, witness, generation, _):
            (witness / "fail_initialization").touch()

            offering = await prepare_scientific_offering(
                str(endpoint),
                generation.lane,
                DEADLINES,
                reporting=ReportingSettings()
            )

            offering.contribution_type = CheckpointFreeHf
            offering.constructor = "tests.fakes.scientific_contribution:construct_hf"

            try:
                with self.assertRaisesRegex(RuntimeError, "fixture partial initialization failed"):
                    await offering.start()

                self.assertFalse(offering.available)
            finally:
                await offering.retire()

            self.assertTrue(offering.retirement_confirmed)
            self.assertEqual((witness / "loads").read_text().splitlines(), ["loaded"])
            self.assertEqual((witness / "closed").read_text().splitlines(), ["closed"])
            self.assertEqual(list(scratch.iterdir()), [])

    async def test_cancelled_startup_waiter_keeps_original_sdk_start_for_cleanup(self):
        with process_owner("hf") as (endpoint, scratch, witness, generation, _):
            (witness / "block_initialization").touch()

            offering = await prepare_scientific_offering(
                str(endpoint),
                generation.lane,
                DEADLINES,
                reporting=ReportingSettings()
            )

            offering.contribution_type = CheckpointFreeHf
            offering.constructor = "tests.fakes.scientific_contribution:construct_hf"
            starting = asyncio.create_task(offering.start())

            try:
                async with asyncio.timeout(2):
                    while not (witness / "loads").exists():
                        await asyncio.sleep(0.01)

                starting.cancel()

                with self.assertRaises(asyncio.CancelledError):
                    await starting

                self.assertFalse(offering.available)
            finally:
                (witness / "release_initialization").touch()
                await offering.retire()

            self.assertTrue(offering.retirement_confirmed)
            self.assertEqual((witness / "loads").read_text().splitlines(), ["loaded"])
            self.assertEqual((witness / "closed").read_text().splitlines(), ["closed"])
            self.assertEqual(list(scratch.iterdir()), [])

    async def test_scientific_close_failure_remains_distinct_from_native_scratch_release(self):
        with process_owner("chf") as (endpoint, scratch, witness, generation, _):
            (witness / "fail_close").touch()

            reporting = ReportingSettings.from_config(
                {
                    "logging": {"level": "INFO"},
                    "diagnostics": {"operator": ["public", "operator", "external"], "job": [], "model": []},
                }
            )

            offering = await prepare_scientific_offering(
                str(endpoint),
                generation.lane,
                DEADLINES,
                reporting=reporting,
            )

            offering.contribution_type = CheckpointFreeChf
            offering.constructor = "tests.fakes.scientific_contribution:construct_chf"

            await offering.start()

            with self.assertRaises(Exception) as raised:
                await offering.retire()

            self.assertIs(raised.exception, offering.withdrawal_cause)

            diagnostics = [
                failure_evidence(failure.cause, secrets=(), reporting=reporting)
                for failure in offering.retirement_observation.failures
            ]

            self.assertIn("fixture scientific close failed", json.dumps(diagnostics))

            restricted_diagnostics = [
                failure_evidence(failure.cause, secrets=(), reporting=ReportingSettings())
                for failure in offering.retirement_observation.failures
            ]

            self.assertNotIn("fixture scientific close failed", json.dumps(restricted_diagnostics))
            self.assertTrue(offering.retirement_requested)
            self.assertTrue(offering.retirement_confirmed)
            self.assertFalse(offering.available)
            self.assertTrue(offering.host.session.retirement.scratch_released)
            self.assertEqual(list(scratch.iterdir()), [])

            with self.assertRaises(RuntimeError):
                offering.open_analysis(reporting=reporting)

    async def test_blocked_scientific_close_requires_native_kill_without_claiming_successful_close(self):
        with process_owner("hf") as (endpoint, scratch, witness, generation, _):
            (witness / "block_close").touch()
            (witness / "ignore_term").touch()

            offering = await prepare_scientific_offering(
                str(endpoint),
                generation.lane,
                replace(DEADLINES, close_seconds=1),
                reporting=ReportingSettings()
            )

            offering.contribution_type = CheckpointFreeHf
            offering.constructor = "tests.fakes.scientific_contribution:construct_hf"

            await offering.start()
            process_id = offering.host.process_id
            retiring = asyncio.create_task(offering.retire())

            try:
                async with asyncio.timeout(2):
                    while not (witness / "close_entered").exists():
                        if retiring.done():
                            await retiring

                        await asyncio.sleep(0.01)

                os.kill(process_id, 0)
                self.assertFalse(retiring.done())
                self.assertTrue(offering.retirement_requested)
                self.assertFalse(offering.retirement_confirmed)
                self.assertFalse(offering.available)
            except BaseException:
                (witness / "release_close").touch()
                await asyncio.gather(retiring, return_exceptions=True)
                raise

            with self.assertRaises(Exception) as raised:
                await retiring

            self.assertIs(raised.exception, offering.withdrawal_cause)

            diagnostics = [
                failure_evidence(failure.cause, secrets=())
                for failure in offering.retirement_observation.failures
            ]

            self.assertIn("TimeoutError", json.dumps(diagnostics))
            self.assertTrue(offering.retirement_confirmed)

            with self.assertRaises(RuntimeError):
                offering.open_analysis(reporting=ReportingSettings())

            self.assertTrue((witness / "close_entered").exists())
            self.assertFalse((witness / "close_completed").exists())
            self.assertEqual(offering.host.session.retirement.returncode, -signal.SIGKILL)
            self.assertTrue(offering.host.session.retirement.scratch_released)

            with self.assertRaises(ProcessLookupError):
                os.kill(process_id, 0)

            self.assertEqual(list(scratch.iterdir()), [])
            self.assertEqual((witness / "closed").read_text().splitlines(), ["closed"])

    async def test_deferred_start_cannot_acquire_child_after_original_connect_deadline(self):
        with process_owner("hf") as (endpoint, scratch, witness, generation, _):
            offering = await prepare_scientific_offering(
                str(endpoint),
                generation.lane,
                replace(DEADLINES, connect_seconds=0.1),
                reporting=ReportingSettings()
            )

            offering.contribution_type = CheckpointFreeHf
            offering.constructor = "tests.fakes.scientific_contribution:construct_hf"

            try:
                await asyncio.sleep(0.2)

                with self.assertRaises(RunnerStartupUnavailable):
                    await offering.start()

                self.assertFalse(offering.host.session.control_connected)
                self.assertFalse((witness / "loads").exists())
            finally:
                await offering.retire()

            self.assertTrue(offering.retirement_confirmed)
            self.assertEqual(list(scratch.iterdir()), [])

    async def test_lock_admission_and_deferred_start_share_one_connect_deadline(self):
        (facts, _) = scientific_lane_contract("hf")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            preparing = asyncio.create_task(
                prepare_scientific_offering(
                    str(root / "session.sock"),
                    HF_LIFECYCLE_LANE,
                    replace(DEADLINES, connect_seconds=1),
                    reporting=ReportingSettings(),
                )
            )

            await asyncio.sleep(0.6)
            (root / LOCK_NAME).touch(mode=0o600)
            offering = await preparing

            try:
                await asyncio.sleep(0.6)

                with self.assertRaises(RunnerStartupUnavailable):
                    await asyncio.wait_for(offering.start(), timeout=0.3)
            finally:
                await offering.retire()

            self.assertTrue(offering.retirement_confirmed)

    async def test_endpoint_admission_refuses_malformed_resources_and_expired_lock_wait(self):
        (facts, _) = scientific_lane_contract("hf")

        generation = SimpleNamespace(
            lane=HF_LIFECYCLE_LANE if facts.identity is HF_RESULT_IDENTITY else CHF_LIFECYCLE_LANE,
            result_facts=facts
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (endpoint, lock) = (root / "session.sock", root / LOCK_NAME)

            with self.assertRaisesRegex(TimeoutError, "original connect deadline"):
                await prepare_scientific_offering(
                    str(endpoint),
                    generation.lane,
                    replace(DEADLINES, connect_seconds=0.01),
                    reporting=ReportingSettings(),
                )

            endpoint.touch(mode=0o600)

            with self.assertRaisesRegex(ValueError, "Unix socket"):
                await prepare_scientific_offering(
                    str(endpoint),
                    generation.lane,
                    DEADLINES,
                    reporting=ReportingSettings()
                )

            endpoint.unlink()
            lock.touch(mode=0o644)

            with self.assertRaisesRegex(ValueError, "owner-only regular file"):
                await prepare_scientific_offering(
                    str(endpoint),
                    generation.lane,
                    DEADLINES,
                    reporting=ReportingSettings()
                )

            lock.unlink()
            lock.symlink_to(root / "missing-target")

            with self.assertRaises(OSError):
                await prepare_scientific_offering(
                    str(endpoint),
                    generation.lane,
                    DEADLINES,
                    reporting=ReportingSettings()
                )

    async def test_cancelled_retirement_waiter_cannot_reopen_or_restart_model_cleanup(self):
        with process_owner("hf") as (endpoint, scratch, witness, generation, _):
            (witness / "block_close").touch()

            offering = await prepare_scientific_offering(
                str(endpoint),
                generation.lane,
                DEADLINES,
                reporting=ReportingSettings()
            )

            offering.contribution_type = CheckpointFreeHf
            offering.constructor = "tests.fakes.scientific_contribution:construct_hf"

            await offering.start()
            retiring = asyncio.create_task(offering.retire())

            try:
                async with asyncio.timeout(2):
                    while not (witness / "close_entered").exists():
                        await asyncio.sleep(0.01)

                retiring.cancel()

                with self.assertRaises(RuntimeError):
                    offering.open_analysis(reporting=ReportingSettings())
            finally:
                (witness / "release_close").touch()

            with self.assertRaises(asyncio.CancelledError):
                await retiring

            await offering.retire()
            self.assertTrue((witness / "close_completed").exists())
            self.assertEqual((witness / "closed").read_text().splitlines(), ["closed"])
            self.assertEqual(list(scratch.iterdir()), [])
