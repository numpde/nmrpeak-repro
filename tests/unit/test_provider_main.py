"""Keep partial startup and independent runner cleanup with the composition root."""

import asyncio
from contextlib import ExitStack
from dataclasses import replace
import signal
import ssl
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from provider_core.api_config import ApiSettings, HttpsSettings
from nmrpeak_provider import provider_main
from nmrpeak_provider.attempt_journal_store import AttemptJournalStateRejected, AttemptJournalStore
from nmrpeak_provider.frozen_generation import FrozenGeneration
from nmrpeak_provider.provider_config import decode_provider_runtime_config
from nmrpeak_provider.provider_startup import ProviderStartup
from nmrpeak_provider.provider_identity_lock import ProviderIdentityLockBusy
from tests.unit.test_attempt_journal_store import journal_directory, start_pending
from tests.unit.test_frozen_generation import FILES, runtime
from tests.fakes.shared_api import SharedApi
from tests.unit.test_runtime_config_v2 import RUNTIME


def runner(name, events, *, start_failure=None, retire_failure=None):
    owner = SimpleNamespace(retirement_confirmed=False, available=False, withdrawal_cause=None)

    async def start():
        events.append(name + ":start")
        if start_failure is not None:
            raise start_failure
        owner.available = True

    async def retire():
        events.append(name + ":retire")
        if retire_failure is not None:
            raise retire_failure
        owner.retirement_confirmed = True
        owner.available = False

    def withdraw(cause):
        owner.available = False
        owner.withdrawal_cause = cause

    owner.start, owner.retire = start, retire
    owner.withdraw, owner.request_retirement = withdraw, Mock()
    return owner


class ProviderEntrypointTests(unittest.IsolatedAsyncioTestCase):
    def test_startup_read_and_lock_close_failures_are_both_preserved(self):
        primary = RuntimeError("captured input unavailable")
        cleanup = OSError("identity lock close failed")
        lock = SimpleNamespace(close=Mock(side_effect=cleanup))
        readiness = Mock()
        with (
            patch.object(provider_main.ProviderReadiness, "begin", return_value=readiness),
            patch.object(provider_main.ProviderIdentityLock, "acquire_volume", return_value=lock),
            patch.object(provider_main, "load_provider_configuration", return_value=decode_provider_runtime_config(RUNTIME)),
            patch.object(provider_main, "load_provider_startup", side_effect=primary),
            self.assertRaises(BaseExceptionGroup) as caught,
        ):
            provider_main.run_provider()
        self.assertEqual(caught.exception.exceptions, (primary, cleanup))
        readiness.close.assert_called_once()

    def test_invalid_configuration_leaves_runtime_ownership_untouched(self):
        failure = ValueError("Fixture invalid deployment")
        with patch.object(provider_main, "load_provider_configuration", side_effect=failure), \
             patch.object(provider_main.ProviderReadiness, "begin") as readiness, \
             patch.object(provider_main.ProviderIdentityLock, "acquire_volume") as acquire, \
             self.assertRaises(ValueError) as caught:
            provider_main.run_provider()
        self.assertIs(caught.exception, failure)
        readiness.assert_not_called()
        acquire.assert_not_called()

    def test_duplicate_start_cannot_clear_the_live_owners_readiness(self):
        busy = ProviderIdentityLockBusy("Fixture live owner")
        with patch.object(provider_main, "load_provider_configuration", return_value=decode_provider_runtime_config(RUNTIME)), \
             patch.object(provider_main.ProviderIdentityLock, "acquire_volume", side_effect=busy), \
             patch.object(provider_main.ProviderReadiness, "begin") as readiness, \
             patch.object(provider_main, "load_provider_startup") as protected_inputs, \
             self.assertRaises(ProviderIdentityLockBusy) as caught:
            provider_main.run_provider()
        self.assertIs(caught.exception, busy)
        readiness.assert_not_called()
        protected_inputs.assert_not_called()

    def test_runtime_effects_require_the_identity_lock_and_empty_legacy_guard(self):
        frozen = FrozenGeneration("sha256:" + "1" * 64, runtime(), FILES)
        settings = ApiSettings(SharedApi({}).identity,
                               HttpsSettings(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), 30, 20), "web")
        binding = SimpleNamespace(api={"provider_ref": "provider:nmrpeak"})
        definition = SimpleNamespace(selected=Mock(return_value=binding), request_seconds=5)
        readiness = Mock()
        held = False

        def close_lock():
            nonlocal held
            held = False

        def acquire_lock(*_arguments):
            nonlocal held
            held = True
            return SimpleNamespace(close=close_lock, provider_ref="provider:nmrpeak")

        def guard(_path):
            self.assertTrue(held)

        async def serve(**arguments):
            self.assertTrue(held)
            guarded.assert_called_once()
            self.assertEqual(arguments["provider_ref"], "provider:nmrpeak")
            self.assertEqual(arguments["settings"].http.proxy_socket, "/routes/selected/proxy.sock")
            self.assertIsNone(settings.http.proxy_socket)
            arguments["identity_lock"].close()

        guarded, serving = Mock(side_effect=guard), AsyncMock(side_effect=serve)
        startup = ProviderStartup(
            decode_provider_runtime_config(RUNTIME),
            replace(settings, http=replace(settings.http, proxy_socket="/routes/selected/proxy.sock")),
            "provider:nmrpeak", object(),
        )

        def read_while_locked(result):
            self.assertTrue(held)
            return result

        def read_configuration(*_arguments):
            self.assertFalse(held)
            return startup.configured

        def begin_readiness():
            self.assertTrue(held)
            return readiness

        replacements = {
            "load_provider_configuration": Mock(side_effect=read_configuration),
            "load_provider_startup": Mock(side_effect=lambda *_args: read_while_locked(startup)),
            "load_frozen_generation": Mock(side_effect=lambda *_args, **_kw: read_while_locked(frozen)),
            "load_openai_chat_endpoint_specs": Mock(side_effect=lambda *_args: read_while_locked(())),
            "InputInterpreter": Mock(), "_require_empty_legacy_journal": guarded,
            "_serve": serving,
        }
        with ExitStack() as stack:
            for name, replacement in replacements.items():
                stack.enter_context(patch.object(provider_main, name, replacement))
            stack.enter_context(patch.object(provider_main.ProviderReadiness, "begin", side_effect=begin_readiness))
            stack.enter_context(patch.object(provider_main.ProviderIdentityLock, "acquire_volume", side_effect=acquire_lock))
            provider_main.run_provider()
            self.assertFalse(held)
            blocked = RuntimeError("Retained legacy work blocks startup")
            guarded.side_effect = blocked
            with self.assertRaises(RuntimeError) as caught:
                provider_main.run_provider()
            self.assertIs(caught.exception, blocked)
            serving.assert_awaited_once()
            previous_reads = replacements["load_frozen_generation"].call_count
            startup = replace(startup, provider_ref="provider:other")
            with self.assertRaisesRegex(ValueError, "another provider identity lock"):
                provider_main.run_provider()
            self.assertFalse(held)
            self.assertEqual(replacements["load_frozen_generation"].call_count, previous_reads)
            replacements["load_provider_startup"].side_effect = RuntimeError("captured input unavailable")
            with self.assertRaisesRegex(RuntimeError, "captured input unavailable"):
                provider_main.run_provider()
            self.assertFalse(held)
        self.assertFalse(held)
        self.assertEqual(readiness.close.call_count, 4)

    async def test_unavailable_offering_still_retires(self):
        events = []
        owner = runner("hf", events)
        self.assertEqual(await provider_main._retire_runners(owner, None), [])
        self.assertEqual(events, ["hf:retire"])
        self.assertTrue(owner.retirement_confirmed)

    async def test_pending_retirement_cannot_prevent_original_sibling_cleanup(self):
        for blocked in (0, 1):
            release = asyncio.Event()
            completed = (asyncio.Event(), asyncio.Event())
            owners = (runner("hf", []), runner("chf", []))
            originals = {}

            async def cleanup(index):
                if index == blocked:
                    await release.wait()
                completed[index].set()

            for index, owner in enumerate(owners):
                def request(index=index):
                    originals[index] = asyncio.create_task(cleanup(index))
                    return originals[index]

                async def observe(index=index):
                    await asyncio.shield(originals[index])
                    owners[index].retirement_confirmed = True

                owner.request_retirement = Mock(side_effect=request)
                owner.retire = observe
            retiring = asyncio.create_task(provider_main._retire_runners(*owners))
            try:
                await asyncio.wait_for(completed[1 - blocked].wait(), 1)
                self.assertFalse(completed[blocked].is_set())
                self.assertFalse(retiring.done())
            finally:
                release.set()
                failures = await asyncio.wait_for(retiring, 1)
            self.assertEqual(failures, [])
            for owner in owners:
                self.assertTrue(owner.retirement_confirmed)

    async def test_failed_retirement_request_keeps_original_cause_and_starts_sibling(self):
        failure = SystemExit(9)
        hf, chf = runner("hf", []), runner("chf", [])
        hf.request_retirement.side_effect = failure
        hf.retire = AsyncMock()
        self.assertEqual(await provider_main._retire_runners(hf, chf), [failure])
        hf.request_retirement.assert_called_once_with()
        hf.retire.assert_not_awaited()
        self.assertFalse(hf.retirement_confirmed)
        chf.request_retirement.assert_called_once_with()
        self.assertTrue(chf.retirement_confirmed)

    def test_removing_a_product_offering_removes_its_service_and_hello_lane(self):
        frozen = FrozenGeneration("sha256:" + "1" * 64, runtime(), FILES)
        for offering in provider_main.NMRPEAK_PRODUCT.offerings:
            with self.subTest(remaining=offering.implementation_ref):
                product = replace(provider_main.NMRPEAK_PRODUCT, offerings=(offering,))
                with patch.object(provider_main, "NMRPEAK_PRODUCT", product):
                    lanes = provider_main._provider_lanes(frozen)
                self.assertEqual(len(lanes), 1)
                self.assertEqual(lanes[0].analysis_offering.analysis_kind_ref, offering.analysis_kind_ref)
                self.assertIs(lanes[0].generation, getattr(frozen.runtime, offering.implementation_ref))

    def test_hello_uses_only_authenticated_frozen_descriptions(self):
        frozen = FrozenGeneration("sha256:" + "1" * 64, runtime(), FILES)
        lanes = provider_main._provider_lanes(frozen)
        self.assertEqual([lane.analysis_offering.description for lane in lanes],
                         [file.content.decode() for file in FILES[:2]])
        self.assertEqual(provider_main._DESCRIPTION,
                         "Generates candidate molecular structures from molecular formula and "
                         "NMR peak-list input. License, attribution, and source details: "
                         "https://numpde.github.io/nmrpeak-repro/")

    def test_entrypoint_logs_application_info_with_utc_timestamps(self):
        program = '''
import logging
from unittest.mock import patch
from nmrpeak_provider.provider_main import main
def run():
    logging.getLogger('nmrpeak_provider.provider_process').info('Hello receipt visible')
    logging.getLogger('nmrpeak_runner.worker').info('Runner progress visible')
    logging.getLogger('httpx').info('Dependency chatter')
with patch('nmrpeak_provider.provider_main.run_provider', run):
    raise SystemExit(main())
'''
        result = subprocess.run([sys.executable, "-P", "-c", program],
                                capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(result.stdout, "")
        self.assertRegex(result.stderr, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z INFO")
        for message in ("Hello receipt visible", "Runner progress visible", "Provider stopped"):
            self.assertIn(message, result.stderr)
        self.assertNotIn("Dependency chatter", result.stderr)

    async def _serve(self, hf, chf, *, service=None, handlers=None, identity_lock=None):
        policy = decode_provider_runtime_config(RUNTIME).policy
        frozen = FrozenGeneration("sha256:" + "1" * 64, runtime(), FILES)
        lanes = provider_main._provider_lanes(frozen)
        process = service or SimpleNamespace(run=AsyncMock(), request_stop=Mock(), shutdown_ready=True)
        handlers = {} if handlers is None else handlers

        def install(number, handler):
            previous = handlers.get(number, signal.SIG_DFL)
            handlers[number] = handler
            return previous

        def construct(**arguments):
            process.lanes = arguments["lanes"]
            return process

        with patch.object(provider_main, "prepare_scientific_offering", side_effect=[hf, chf]), \
                patch.object(provider_main, "ProviderProcess", side_effect=construct), \
                patch.object(provider_main.signal, "signal", side_effect=install):
            await provider_main._serve(
                policy=policy, lanes=lanes, interpreter=object(), settings=SimpleNamespace(identity=SimpleNamespace(origin="https://api.example"), http=SimpleNamespace(exchange_seconds=1, retirement_seconds=1)),
                provider_ref="provider:nmrpeak", publication=object(), outbox_socket="/outbox/http.sock", announcement=object(),
                readiness=SimpleNamespace(publish=Mock(), withdraw=Mock()), identity_lock=identity_lock or Mock(),
            )
        return process

    async def test_client_setup_failure_restores_signals_and_releases_unused_identity(self):
        handlers, identity_lock = {}, Mock()
        failure = ValueError("fixture client setup failure")
        owners = [runner("hf", []), runner("chf", [])]

        with patch.object(provider_main, "ProviderClients", side_effect=failure):
            with self.assertRaises(ValueError) as caught:
                await self._serve(*owners, handlers=handlers, identity_lock=identity_lock)

        self.assertIs(caught.exception, failure)
        identity_lock.close.assert_called_once_with()
        self.assertEqual(handlers, {signal.SIGINT: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL})
        self.assertFalse(any(owner.retirement_confirmed for owner in owners))

    async def test_preparation_failure_before_allocation_keeps_the_healthy_lane(self):
        for index in (0, 1):
            failure = OSError("fixture scientific endpoint unavailable")
            healthy = runner("healthy", [])
            selected = [healthy, healthy]
            selected[index] = failure
            async def run(*, on_ready, on_unready):
                failed_lane = service.lanes[index]
                self.assertIsNone(failed_lane.offering)
                self.assertIs(failed_lane.startup_failure, failure)
                self.assertFalse(failed_lane.available)
                self.assertTrue(service.lanes[1 - index].available)
            service = SimpleNamespace(run=AsyncMock(side_effect=run), request_stop=Mock(), shutdown_ready=True)
            await self._serve(*selected, service=service)
            service.run.assert_awaited_once()
            self.assertTrue(healthy.retirement_confirmed)

    async def test_one_ready_offering_does_not_wait_for_blocked_sibling_startup(self):
        for index in (0, 1):
            owners = [runner("hf", []), runner("chf", [])]
            blocked = owners[index]
            entered, release = asyncio.Event(), asyncio.Event()
            start = blocked.start
            async def blocked_start():
                entered.set()
                await release.wait()
                await start()
            blocked.start = blocked_start
            async def run(*, on_ready, on_unready):
                await asyncio.wait_for(entered.wait(), 1)
                self.assertTrue(service.lanes[1 - index].available)
                self.assertFalse(service.lanes[index].available)
                self.assertIs(service.lanes[index].offering, blocked)
                release.set()
                async with asyncio.timeout(1):
                    while not service.lanes[index].available:
                        await asyncio.sleep(0)
            service = SimpleNamespace(run=AsyncMock(side_effect=run), request_stop=Mock(), shutdown_ready=True)
            await self._serve(*owners, service=service)
            self.assertTrue(all(owner.retirement_confirmed for owner in owners))

    async def test_stopping_service_cancels_original_pending_start_before_retirement(self):
        owners = [runner("hf", []), runner("chf", [])]
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def blocked_start():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        owners[0].start = blocked_start
        async def run(*, on_ready, on_unready):
            await asyncio.wait_for(entered.wait(), 1)
        service = SimpleNamespace(run=AsyncMock(side_effect=run), request_stop=Mock(), shutdown_ready=True)
        await self._serve(*owners, service=service)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(all(owner.retirement_confirmed for owner in owners))

    async def test_both_startup_failures_preserve_original_causes_without_serving(self):
        failures = [RuntimeError("fixture HF startup failed"), OSError("fixture CHF startup failed")]
        owners = [runner(name, [], start_failure=cause) for name, cause in zip(("hf", "chf"), failures)]
        service = SimpleNamespace(run=AsyncMock(), request_stop=Mock(), shutdown_ready=True)
        with self.assertRaises(ExceptionGroup) as caught:
            await self._serve(*owners, service=service)
        service.run.assert_not_awaited()
        for cause in failures:
            self.assertIsNotNone(caught.exception.subgroup(lambda error: error is cause))
        self.assertTrue(all(owner.retirement_confirmed for owner in owners))

    async def test_independently_cancelled_startup_is_a_provider_failure(self):
        owners = [runner("hf", []), runner("chf", [])]
        cancellation = asyncio.CancelledError("fixture independently cancelled startup")
        async def cancelled_start():
            raise cancellation
        owners[0].start = cancelled_start
        with self.assertRaises(BaseExceptionGroup) as caught:
            await self._serve(*owners)
        self.assertIsNotNone(caught.exception.subgroup(lambda error: error is cancellation))
        self.assertTrue(owners[0].retirement_confirmed)

    async def test_signal_during_startup_retires_the_retained_owner_without_admission(self):
        events, handlers = [], {}
        hf, chf = runner("hf", events), runner("chf", events)

        async def interrupted_start():
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            await asyncio.sleep(0)

        hf.start = interrupted_start
        service = await asyncio.create_task(self._serve(hf, chf, handlers=handlers))
        service.run.assert_not_awaited()
        self.assertTrue(hf.retirement_confirmed)
        self.assertFalse(chf.retirement_confirmed)
        self.assertEqual(events, ["hf:retire"])
        self.assertEqual(handlers, {signal.SIGINT: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL})

    async def test_signal_during_service_requests_admission_stop_then_retires_runners(self):
        events, handlers = [], {}
        hf, chf = runner("hf", events), runner("chf", events)

        async def run(*, on_ready, on_unready):
            on_ready()
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        service = SimpleNamespace(run=AsyncMock(side_effect=run), request_stop=Mock(), shutdown_ready=True)
        await self._serve(hf, chf, service=service, handlers=handlers)
        service.request_stop.assert_called_once()
        self.assertTrue(hf.retirement_confirmed and chf.retirement_confirmed)

    async def test_partial_startup_keeps_the_healthy_offering_in_service(self):
        for failed_index in (0, 1):
            events = []
            failure = RuntimeError("fixture offering READY failed")
            owners = [runner(name, events, start_failure=failure if index == failed_index else None)
                      for index, name in enumerate(("hf", "chf"))]
            async def run(*, on_ready, on_unready):
                self.assertFalse(owners[failed_index].available)
                self.assertTrue(owners[1 - failed_index].available)
                self.assertIs(owners[failed_index].withdrawal_cause, failure)
                owners[failed_index].request_retirement.assert_called_once()
                self.assertFalse(any(owner.retirement_confirmed for owner in owners))
            service = SimpleNamespace(run=AsyncMock(side_effect=run), request_stop=Mock(), shutdown_ready=True)
            await self._serve(*owners, service=service)
            service.run.assert_awaited_once()
            self.assertTrue(all(owner.retirement_confirmed for owner in owners))

    async def test_independent_retirement_failure_cannot_hide_primary_or_skip_sibling(self):
        events = []
        primary = RuntimeError("CHF admission failed")
        cleanup = BaseExceptionGroup("HF retirement failed", [SystemExit(7)])
        hf = runner("hf", events, retire_failure=cleanup)
        chf = runner("chf", events, start_failure=primary)
        with self.assertRaises(BaseExceptionGroup) as caught:
            await self._serve(hf, chf)
        self.assertEqual(caught.exception.exceptions, (primary, cleanup))
        self.assertTrue(chf.retirement_confirmed)

    async def test_later_runtime_failure_keeps_contained_startup_and_independent_cleanup_causes(self):
        for fails_cleanup in (False, True):
            startup = RuntimeError("fixture earlier CHF startup fault")
            runtime = OSError("fixture later shared API failure")
            cleanup = RuntimeError("fixture independent HF retirement failure")
            owners = (runner("hf", [], retire_failure=cleanup if fails_cleanup else None),
                      runner("chf", [], start_failure=startup))
            service = SimpleNamespace(run=AsyncMock(side_effect=runtime), request_stop=Mock(), shutdown_ready=True)
            with self.assertRaises(BaseExceptionGroup) as caught:
                await self._serve(*owners, service=service)
            for cause in (startup, runtime, cleanup) if fails_cleanup else (startup, runtime):
                self.assertIsNotNone(caught.exception.subgroup(lambda member: member is cause))
            self.assertTrue(owners[1].retirement_confirmed)

    async def test_background_fatal_failure_retires_loaded_runners(self):
        events = []
        failure = BaseExceptionGroup("Background failure", [SystemExit(0)])
        service = SimpleNamespace(run=AsyncMock(side_effect=failure), request_stop=Mock(), shutdown_ready=True)
        hf, chf = runner("hf", events), runner("chf", events)
        with self.assertRaises(BaseExceptionGroup) as caught:
            await self._serve(hf, chf, service=service)
        self.assertIsNotNone(caught.exception.subgroup(lambda cause: cause is failure))
        self.assertTrue(hf.retirement_confirmed and chf.retirement_confirmed)

    async def test_successful_service_run_still_retires_both_loaded_runners(self):
        events = []
        hf, chf = runner("hf", events), runner("chf", events)
        service = await self._serve(hf, chf)
        service.run.assert_awaited_once()
        self.assertTrue(hf.retirement_confirmed and chf.retirement_confirmed)

    def test_legacy_guard_refuses_original_records_without_mutating_them(self):
        with journal_directory() as root:
            with AttemptJournalStore(root, maximum_records=1) as store:
                store.admit(start_pending("1"))
            before = {p.name: p.read_bytes() for p in root.iterdir()}
            with self.assertRaisesRegex(RuntimeError, "legacy Attempt records"):
                provider_main._require_empty_legacy_journal(root)
            self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_unreadable_legacy_state_cannot_be_treated_as_empty(self):
        with journal_directory() as root:
            (root / "unexpected").write_bytes(b"unrecognized state")
            with self.assertRaises(AttemptJournalStateRejected):
                provider_main._require_empty_legacy_journal(root)
            self.assertEqual((root / "unexpected").read_bytes(), b"unrecognized state")

    def test_background_exit_zero_is_a_failure_at_the_cli_boundary(self):
        with patch.object(provider_main, "run_provider", side_effect=SystemExit(0)), \
                patch.object(provider_main, "configure_process_logging"), \
                self.assertLogs(provider_main._LOG, level="ERROR"):
            self.assertEqual(provider_main.main(), 1)

    def test_diagnostic_failure_retains_the_original_process_failure(self):
        primary = RuntimeError("Private runtime failure")
        diagnostic = SystemExit(0)
        with patch.object(provider_main, "run_provider", side_effect=primary), \
                patch.object(provider_main, "configure_process_logging"), \
                patch.object(provider_main._LOG, "error", side_effect=diagnostic):
            with self.assertRaises(BaseExceptionGroup) as caught:
                provider_main.main()
        self.assertEqual(caught.exception.exceptions, (primary, diagnostic))

    def test_cli_diagnostic_exit_zero_cannot_report_success_or_print_private_traceback(self):
        program = '''
import runpy
from unittest.mock import Mock, patch
readiness = Mock()
with patch('nmrpeak_provider.provider_readiness.ProviderReadiness.begin', return_value=readiness), \\
     patch('nmrpeak_provider.provider_startup.read_startup_input', side_effect=RuntimeError('private-runtime-sentinel')), \\
     patch('logging.Logger.error', side_effect=SystemExit(0)):
    try:
        runpy.run_module('nmrpeak_provider.provider_main', run_name='__main__')
    finally:
        readiness.close.assert_not_called()
'''
        result = subprocess.run([sys.executable, "-P", "-c", program], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(b"private-runtime-sentinel", result.stdout + result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
