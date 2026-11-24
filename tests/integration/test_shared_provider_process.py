"""Run both real NMR adapters through SDK controllers and durable shared IPC."""

import asyncio
import json
import os
from base64 import b64decode
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
import tempfile
import signal
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from provider_core.delivery_client import DeliveryClient, DeliveryEndpoint, DeliveryUnavailable
from provider_core.api import ApiFailure
from provider_core.delivery_ipc import DeliveryInbox
from provider_core.api_config import api_settings_with_material
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
from provider_core.delivery_store import DeliveryFull, DeliveryOutcome, DeliveryQueue, QueueLimits
from provider_core.analysis import AnalysisOutcomeUnresolved, ObservedWorkerCrash, PreparedAnalysis
from provider_core.attempt_record import TerminalOperation
from provider_core.adapters.nmr.v1.attempt_request import fail_body, start_body
from provider_core.controller import ControllerFailed
from provider_core.execution import AttemptExecutor, ExecutionFailed, ExecutionRefused, ExecutionStopRequested, ObservationGapExpired
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering
from provider_core.producer_checkpoint import SuppressedCheckpoint
from provider_core.ownership import AttemptClaims, LiveAttemptLimits

from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.input_interpreter import InputInterpreter
from nmrpeak_provider.interpreter import InterpreterTool, InterpreterUnavailable, InterpreterUnavailableReason
from nmrpeak_provider.interpreter_policy import InterpreterPolicy
from nmrpeak_provider.openai_chat_interpreter import OpenAIChatEndpointSpec
from provider_core.interpreter import Interpreter
from nmrpeak_provider.canonical_json import canonical_json_bytes
from nmrpeak_provider.product_result import canonical_result_bytes
from nmrpeak_provider.provider_config import ObservationPolicy, ProviderProcessPolicy
from nmrpeak_provider.provider_process import ProviderAnnouncement, ProviderLane, ProviderProcess
from nmrpeak_provider.provider_readiness import ProviderReadiness, is_provider_ready
from tests.fakes.model_http import LoopbackHTTP, Reply, reply
from tests.fakes.shared_api import ApiTransport, SharedApi
from provider_core.network import NetworkIOObservation
from provider_core.transport import ExchangeFailed, HttpResponse
from tests.unit.test_analysis_session import scientific_lane, calls, wait_for_call
from tests.fakes.interpreter_values import HF_VALUE, VALUE
from tests.unit.test_analysis_session import interpreter
from tests.unit.test_provider_startup_inputs import credential_bytes


class SharedProviderProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_readiness_withdraws_while_hello_remains_in_recovery(self):
        service = await self._idle_process()
        path = service.delivery.endpoint.socket_path.parent / "ready"
        readiness = ProviderReadiness.begin(path)
        recovering = asyncio.Event()
        publish = service.publisher.api.publish_hello
        count = 0
        async def hello(**arguments):
            nonlocal count
            count += 1
            if count == 1:
                return await publish(**arguments)
            recovering.set()
            raise ApiFailure("hello", "fixture rate limit", response=SimpleNamespace(
                status=429, headers=((b"retry-after", b"30"),)))
        original = None
        try:
            with patch.object(service.publisher.api, "publish_hello", side_effect=hello), \
                 patch.object(service.publisher.api, "can_refresh_hello", return_value=True):
                original = asyncio.create_task(service.run(on_ready=readiness.publish,
                                                           on_unready=readiness.withdraw))
                async with asyncio.timeout(5):
                    while not is_provider_ready(path):
                        await asyncio.sleep(0.01)
                    service.lanes[0].offering.withdraw(RuntimeError("fixture first withdrawal"))
                    await recovering.wait()
                    service.lanes[1].offering.withdraw(RuntimeError("fixture last withdrawal"))
                    while is_provider_ready(path):
                        await asyncio.sleep(0.01)
                self.assertFalse(original.done())
                self.assertFalse(service._stop.is_set())
                self.assertEqual(count, 2)
        finally:
            service.request_stop()
            try:
                if original is not None:
                    await asyncio.wait_for(original, 5)
            finally:
                readiness.close()

    async def test_scientific_failure_withdraws_only_its_offering_and_updates_readiness(self):
        for index in (0, 1):
            with self.subTest(failed_lane=index):
                service = await self._idle_process()
                failed, healthy = service.lanes[index], service.lanes[1 - index]
                backend = service.api._transport.api
                def source(lane):
                    kind = lane.generation.generation.analysis_kind_ref
                    value = HF_VALUE if lane is service.lanes[0] else VALUE
                    return kind, canonical_json_bytes(value)
                backend.inputs["job:failing"] = source(failed)
                (failed.offering.witness / "fail_generate").touch()
                root = service.delivery.endpoint.socket_path.parent
                (root / "state").mkdir(mode=0o700)
                queue = DeliveryQueue(root / "state", limits=QueueLimits(4, 1048576, 4, 1048576))
                inbox = DeliveryInbox(queue, (service.delivery.endpoint,), request_seconds=2,
                                      on_accepted=Mock(), on_failure=Mock(),
                                      binding_status=lambda _endpoint: {"state": "inbox_only"})
                await inbox.start()
                ready, unready = Mock(), Mock()
                original = asyncio.create_task(service.run(on_ready=ready, on_unready=unready))
                async def wait_until(predicate):
                    async with asyncio.timeout(5):
                        while not predicate():
                            if original.done():
                                await original
                                self.fail("Provider exited before the offering-local observation")
                            await asyncio.sleep(0.01)
                def announced(kinds):
                    return any(path == "/provider/v1/hello" and
                               {item['analysis_kind_ref'] for item in body['analysis_offerings']} == kinds
                               for _method, path, body in backend.calls)
                try:
                    healthy_kind = healthy.generation.generation.analysis_kind_ref
                    await wait_until(lambda: not failed.offering.available and announced({healthy_kind}))
                    self.assertFalse(service._stop.is_set())
                    unready.assert_not_called()
                    backend.inputs["job:healthy"] = source(healthy)
                    backend.inputs["job:withdrawn"] = source(failed)
                    await wait_until(lambda: len(queue.inventory(backend.origin, backend.provider_ref)) == 2)
                    self.assertEqual(set(backend.started), {"job:failing", "job:healthy"})
                    self.assertEqual(calls(healthy.offering.witness, "generated"), ["generated"])
                    self.assertEqual(calls(healthy.offering.witness, "loads"), ["loaded"])
                    self.assertFalse(original.done())
                    healthy.offering.withdraw(RuntimeError("fixture second offering withdrawal"))
                    await wait_until(lambda: unready.called and announced(set()))
                    ready.assert_called_once()
                    self.assertFalse(service._stop.is_set())
                finally:
                    service.request_stop()
                    try:
                        await asyncio.wait_for(original, 5)
                    finally:
                        await inbox.close()
                        queue.close()

    async def test_withdrawal_while_reading_input_prevents_new_attempt_admission(self):
        service = await self._idle_process(with_job=True)
        lane = service.lanes[0]
        read = service.api.job_input
        async def withdraw_after_input(*args, **kwargs):
            instructions = await read(*args, **kwargs)
            lane.offering.withdraw(RuntimeError("fixture withdrawal during input read"))
            return instructions
        with patch.object(service.api, "job_input", side_effect=withdraw_after_input):
            self.assertIsNone(await service._select(lane))
        self.assertFalse(service.api._transport.api.started)
        self.assertTrue(service.lanes[1].offering.available)
        await service._drain()

    async def test_diagnostic_sink_failure_does_not_block_next_selected_job(self):
        service = await self._idle_process()
        lane = service.lanes[0]
        diagnostic = RuntimeError("private diagnostic failure")
        first = SimpleNamespace(diagnostic_failure=diagnostic)
        second = SimpleNamespace(diagnostic_failure=None)
        runs = 0

        async def run(_pending):
            nonlocal runs
            runs += 1
            if runs == 2:
                service._stop.set()
            return None

        controller = SimpleNamespace(run=run)
        with patch("nmrpeak_provider.provider_process.NmrpeakAnalysisSession", side_effect=[first, second]), \
             patch.object(service, "_select", AsyncMock(return_value=(object(), object()))), \
             patch.object(service, "_controller", return_value=controller), \
             patch("nmrpeak_provider.provider_process._LOG.warning", side_effect=RuntimeError("logging unavailable")):
            await service._lane_loop(lane)
        self.assertEqual(runs, 2)
        self.assertIsInstance(service.diagnostic_failure, RuntimeError)

    @asynccontextmanager
    async def _interpreter_executor_fixture(self, *, script, runner=None):
        # Reuse the maintained service/controller composition rather than model
        # executor ownership in a second fixture.
        service = await self._idle_process(with_job=True)
        lane = service.lanes[0]
        if runner is not None:
            self.assertEqual(runner.result_facts, lane.generation.result_facts)
            lane.offering = runner
        service.policy = replace(service.policy, forced_join_seconds=0.05)
        backend = service.api._transport.api
        backend.inputs["job:hf"] = (lane.generation.generation.analysis_kind_ref,
                                    b"Interpret these proton peaks.")
        server = await LoopbackHTTP(script).start()
        configured = InputInterpreter((OpenAIChatEndpointSpec(
            configuration_id="fixture", url=server.base_url + "/chat/completions",
            api_key="fixture-key", model="fixture-model", trust=server.trust,
        ),), InterpreterPolicy(interpretation_timeout_seconds=20))
        service.interpreter = configured

        endpoint = service.delivery.endpoint
        state = endpoint.socket_path.parent / "interpreter-state"
        state.mkdir(mode=0o700)
        queue = DeliveryQueue(state, limits=QueueLimits(4, 1048576, 4, 1048576))
        accepted = asyncio.Event()
        inbox = DeliveryInbox(queue, (endpoint,), request_seconds=2,
                              on_accepted=lambda _endpoint: accepted.set(), on_failure=Mock(),
                              binding_status=lambda _endpoint: {"state": "inbox_only"})
        await inbox.start()
        pending, instructions = await service._select(lane)
        session = NmrpeakAnalysisSession(lane.generation, lane.offering, configured)
        controller = service._controller(lane, session, pending, instructions)
        lane.controller = controller
        failures = []
        try:
            yield service, controller, pending, session, server, queue, accepted
        except BaseException as cause:
            failures.append(cause)
        # Each witness releases held operations before leaving. Failed science
        # cleanup must not erase a body failure or skip independent test peers.
        async def drain():
            if controller.last_failure is None:
                await service._drain()
            else:
                with self.assertRaises(BaseExceptionGroup) as caught:
                    await service._drain()
                original, unexpected = caught.exception.split(lambda cause: cause is controller.last_failure)
                self.assertIsNotNone(original)
                self.assertIsNone(unexpected)
                self.assertTrue(controller.shutdown_ready)

        for close in (drain, inbox.close, server.close):
            try:
                await close()
            except BaseException as cause:
                failures.append(cause)
        try:
            queue.close()
        except BaseException as cause:
            failures.append(cause)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("Service fixture body and independent cleanup failures", failures)

    async def test_prompt_failure_propagates_through_controller_without_publication(self):
        prompt_failure = PermissionError(13, "Cannot read interpreter prompt: fixture-key")
        observed = []
        prepare = NmrpeakAnalysisSession.prepare

        async def observe_prepare(session, *args, **kwargs):
            try:
                return await prepare(session, *args, **kwargs)
            except InterpreterUnavailable as failure:
                observed.append(failure)
                raise

        async with self._interpreter_executor_fixture(script=[]) as (
                service, controller, pending, session, server, queue, accepted):
            with patch("nmrpeak_provider.input_interpreter._read_prompt", side_effect=prompt_failure) as read_prompt, \
                 patch.object(NmrpeakAnalysisSession, "prepare", observe_prepare):
                with self.assertRaises(ControllerFailed) as caught:
                    await asyncio.wait_for(controller.run(pending), 3)
            original, = observed
            self.assertIs(caught.exception, controller.last_failure)
            self.assertIs(original, caught.exception.cause.cause)
            self.assertIs(prompt_failure, original.__cause__)
            self.assertIs(InterpreterUnavailableReason.PROMPT_UNAVAILABLE, original.reason)
            read_prompt.assert_called_once()
            self.assertTrue(controller.shutdown_ready)
            self.assertIn(controller, service._claims.live_owners())
            self.assertTrue(session._retirement.done())
            self.assertIsNone(session._retirement.exception())
            self.assertTrue(session._interpretation._closed)
            self.assertTrue(session.offering.available)
            self.assertFalse(session.offering.retirement_requested)
            self.assertEqual([], calls(session.offering.witness, "prepared"))
            self.assertEqual([], server.requests)
            self.assertFalse(accepted.is_set())
            self.assertFalse(queue.inventory(controller.scope.api_origin, controller.scope.provider_ref))
            backend = service.api._transport.api
            self.assertFalse(any(path.endswith(("/fail", "/complete")) for _, path, _ in backend.calls))

    async def test_executor_retires_inflight_interpreter_http(self):
        release, endpoint_retired = asyncio.Event(), asyncio.Event()
        original_prepare_tasks = []
        prepare = NmrpeakAnalysisSession.prepare
        retire = Interpreter.retire

        async def watched_prepare(session, *args, **kwargs):
            original_prepare_tasks.append(asyncio.current_task())
            return await prepare(session, *args, **kwargs)

        async def watched_retire(owner):
            await retire(owner)
            endpoint_retired.set()

        async with self._interpreter_executor_fixture(
                script=[Reply(wait_for=release)]) as (service, controller, pending, session, server, queue, _):
            with patch.object(NmrpeakAnalysisSession, "prepare", watched_prepare), \
                 patch.object(Interpreter, "retire", watched_retire):
                original = asyncio.create_task(controller.run(pending))
                try:
                    await asyncio.wait_for(server.request_seen.wait(), 2)
                    controller.request_stop()
                    await asyncio.wait_for(endpoint_retired.wait(), 2)
                    with self.assertRaises(ControllerFailed):
                        await asyncio.wait_for(asyncio.shield(original), 2)
                    executor = controller.operation
                    self.assertIs(type(executor), AttemptExecutor)
                    self.assertTrue(session._interpretation._shared.retirement_confirmed)
                    self.assertEqual(len(original_prepare_tasks), 1)
                    prepare_task = original_prepare_tasks[0]
                    self.assertEqual(len(server.requests), 1)

                    release.set()
                    done, _ = await asyncio.wait((prepare_task,), timeout=2)
                    self.assertIn(prepare_task, done)
                    await executor.settle()
                    self.assertTrue(executor.retirement_confirmed)
                    self.assertTrue(executor.work_settled)
                    self.assertTrue(executor.shutdown_ready)
                    self.assertIn(controller, service._claims.live_owners())
                    self.assertEqual(len(server.requests), 1)
                    self.assertFalse(queue.inventory(controller.scope.api_origin,
                                                     controller.scope.provider_ref))
                finally:
                    release.set()
                    controller.request_stop()
                    await asyncio.gather(original, return_exceptions=True)

    async def test_observed_validation_crash_handoff_precedes_held_interpreter_cleanup(self):
        cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
        captured_crashes = []
        retire = Interpreter.retire
        call_science = NmrpeakAnalysisSession._observe

        async def held_retire(owner):
            cleanup_entered.set()
            await cleanup_release.wait()
            await retire(owner)

        async def watched_science(session, *args, **kwargs):
            try:
                return await call_science(session, *args, **kwargs)
            except ObservedWorkerCrash as crash:
                captured_crashes.append(crash)
                raise

        completion = {"choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None, "tool_calls": [{
                "id": "fixture-validation", "type": "function", "function": {
                    "name": "submit_interpretation",
                    "arguments": json.dumps({"value": HF_VALUE}),
                },
            }],
        }}]}
        async with scientific_lane("hf", markers=("crash_prepare",)) as (_, runner, _, _):
            async with self._interpreter_executor_fixture(
                    script=[reply(completion)], runner=runner) as (
                        service, controller, pending, _, server, queue, accepted):
                submit = controller.delivery.submit
                submissions = 0
                handoff_acked = asyncio.Event()
                other_lane = service.lanes[1]
                service.api._transport.api.inputs['job:other'] = (
                    other_lane.generation.generation.analysis_kind_ref, canonical_json_bytes(VALUE))

                async def pressured_submit(outcome):
                    nonlocal submissions
                    submissions += 1
                    if submissions == 1:
                        raise DeliveryFull('Fixture report capacity is temporarily full')
                    acknowledgement = await submit(outcome)
                    handoff_acked.set()
                    return acknowledgement

                with patch.object(Interpreter, "retire", held_retire), \
                     patch.object(NmrpeakAnalysisSession, "_observe", watched_science), \
                     patch.object(controller.delivery, "submit", pressured_submit):
                    original = asyncio.create_task(controller.run(pending))
                    try:
                        await asyncio.wait_for(cleanup_entered.wait(), 3)
                        await asyncio.wait_for(accepted.wait(), 3)
                        await asyncio.wait_for(handoff_acked.wait(), 3)
                        self.assertGreaterEqual(submissions, 2)
                        self.assertTrue(service._admission_paused.is_set())
                        service._clear_delivery_pressure()
                        self.assertFalse(service._admission_paused.is_set())
                        other = await service._select(other_lane)
                        self.assertEqual(other[0].input.job_ref, 'job:other')
                        self.assertIn(controller, service._claims.live_owners())
                        executor = controller.operation
                        self.assertIs(type(executor), AttemptExecutor)
                        self.assertEqual(len(captured_crashes), 1)
                        self.assertIs(type(captured_crashes[0]), ObservedWorkerCrash)
                        self.assertIs(executor.observed_crash, captured_crashes[0])
                        self.assertIs(executor.observed_crash.runner, runner.host.session)
                        self.assertIs(executor.observed_crash.native_exit, runner.host.session.original_exit)
                        self.assertEqual(runner.host.session.original_exit.returncode, 17)
                        self.assertFalse(executor.retirement_confirmed)
                        self.assertFalse(executor.work_settled)
                        self.assertFalse(executor.shutdown_ready)
                        self.assertEqual(len(server.requests), 1)
                        reports = queue.inventory(controller.scope.api_origin, controller.scope.provider_ref)
                        self.assertEqual(len(reports), 1)
                        item = queue.next_pending(controller.scope.api_origin, controller.scope.provider_ref)
                        self.assertEqual(json.loads(item.body)["failure_code"], "worker_crashed")
                        # The bounded observation may fail while its exact
                        # cleanup child remains held; delivery already won.
                        with self.assertRaises(ControllerFailed):
                            await asyncio.wait_for(asyncio.shield(original), 2)
                        cleanup_release.set()
                        await controller.settle()
                        self.assertTrue(executor.work_settled)
                        self.assertTrue(executor.shutdown_ready)
                        self.assertTrue(runner.retirement_confirmed)
                        self.assertTrue(any(failure.phase == "worker"
                                            for failure in runner.retirement_observation.failures))
                        self.assertEqual(runner.host.session.retirement.returncode, 17)
                        self.assertEqual(len(queue.inventory(controller.scope.api_origin,
                                                             controller.scope.provider_ref)), 1)
                    finally:
                        cleanup_release.set()
                        await asyncio.gather(original, return_exceptions=True)

    async def test_api_read_recovers_on_original_attempt_before_gap(self):
        await self._api_outage(expires=False)

    async def test_api_read_beyond_gap_before_generation_preserves_attempt(self):
        await self._api_outage(expires=True)

    async def test_api_read_beyond_gap_during_generation_settles_original_work(self):
        await self._api_outage(expires=True, inflight=True)

    async def _api_outage(self, *, expires, inflight=False):
        service = await self._idle_process(with_job=True)
        lane = service.lanes[0]
        channel = lane.offering.witness
        if inflight:
            (channel / "block_generate").touch()
        backend = service.api._transport.api
        pending, instructions = await service._select(lane)
        service.policy = replace(service.policy, observation=ObservationPolicy(
            poll_interval_seconds=0.01, gap_seconds=0.1 if expires else 1,
            retry_max_seconds=0.02))
        session = NmrpeakAnalysisSession(lane.generation, lane.offering, service.interpreter)
        endpoint = service.delivery.endpoint
        state = endpoint.socket_path.parent / "state"
        state.mkdir(mode=0o700)
        queue = DeliveryQueue(state, limits=QueueLimits(4, 1048576, 4, 1048576))
        inbox = DeliveryInbox(queue, (endpoint,), request_seconds=2, on_accepted=Mock(),
                              on_failure=Mock(), binding_status=lambda _endpoint: {"state": "inbox_only"})
        await inbox.start()
        original_exchange = ApiTransport.exchange
        read_refs, interruptions = [], []
        retries, recovered = Mock(), Mock()

        async def interrupted_read(transport, request, *, maximum_bytes, owner=None):
            targeted = request.method == "GET" and "/execution-attempts/" in request.url.path
            if targeted:
                read_refs.append(request.url.path.split("/")[-1])
                if expires and (not inflight or bool(calls(channel, "generated"))):
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError as interruption:
                        (channel / "release_generate").touch()
                        interruptions.append(interruption)
                        transport.last_failure = ExchangeFailed("Fixture read cancelled", primary=interruption)
                        raise
                if not expires and len(read_refs) == 1:
                    failure = TimeoutError("Fixture read timed out")
                    transport.last_failure = ExchangeFailed(
                        "Fixture read failed", primary=failure, network_failure=failure,
                        network_io=NetworkIOObservation(stage="read", error=failure))
                    raise transport.last_failure
            return await original_exchange(transport, request, maximum_bytes=maximum_bytes, owner=owner)

        try:
            with patch.object(ApiTransport, "exchange", interrupted_read), \
                 patch.object(service, "_observation_retry", retries), \
                 patch.object(service, "_observation_recovered", recovered):
                lane.controller = service._controller(lane, session, pending, instructions)
                if expires:
                    with self.assertRaises(ControllerFailed) as caught:
                        await asyncio.wait_for(lane.controller.run(pending), 3)
                    failure = caught.exception.cause.cause
                    self.assertIsInstance(failure, ObservationGapExpired)
                    self.assertTrue(failure.read_started)
                    self.assertEqual(len(interruptions), 1)
                    self.assertIn(lane.controller, service._claims.live_owners())
                    self.assertTrue(lane.offering.available or lane.offering.retirement_requested)
                    self.assertTrue(lane.controller.shutdown_ready)
                    self.assertFalse(queue.inventory(backend.origin, backend.provider_ref))
                else:
                    await asyncio.wait_for(lane.controller.run(pending), 3)
                    retries.assert_called_once()
                    recovered.assert_called_once()
                    self.assertEqual(len(queue.inventory(backend.origin, backend.provider_ref)), 1)
            reference = backend.started["job:hf"]
            self.assertTrue(read_refs)
            self.assertEqual(set(read_refs), {reference})
            starts = [body for _, path, body in backend.calls if path.endswith("/start")]
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0], json.loads(pending.body))
            self.assertEqual(len(calls(channel, "generated")), 0 if expires and not inflight else 1)
            self.assertFalse(any(path.endswith(("/complete", "/fail")) for _, path, _ in backend.calls))
        finally:
            (channel / "release_generate").touch()
            try:
                if expires:
                    with self.assertRaises(BaseExceptionGroup) as caught:
                        await service._drain()
                    original, unexpected = caught.exception.split(lambda cause: cause is lane.controller.last_failure)
                    self.assertIsNotNone(original)
                    self.assertIsNone(unexpected)
                else:
                    await service._drain()
            finally:
                await inbox.close()
                queue.close()

    async def test_retry_after_gates_discovery_for_both_lanes(self):
        service = await self._idle_process()
        failure = ApiFailure("discover", "rate limited", response=SimpleNamespace(
            status=429, headers=((b"retry-after", b"30"),)))
        empty = SimpleNamespace(jobs=(), next_cursor=None)
        with patch("nmrpeak_provider.provider_process.monotonic", side_effect=[100, 100, 101, 130]), \
             patch.object(service.api, "jobs", AsyncMock(side_effect=[failure, empty])) as jobs, \
             patch.object(service.api, "retire", AsyncMock()), \
             patch.object(service.api, "can_retry_job_discovery", return_value=True), \
             patch.object(service, "_notice"):
            self.assertIsNone(await service._select(service.lanes[0]))
            self.assertIsNone(await service._select(service.lanes[1]))
            self.assertEqual(jobs.await_count, 1)
            self.assertIsNone(await service._select(service.lanes[1]))
            self.assertEqual(jobs.await_count, 2)

    async def test_discovery_refusal_without_retry_after_pauses_all_lanes(self):
        for status, code in ((401, "authentication_failed"), (403, "authorization_denied"),
                             (503, "service_unavailable")):
            with self.subTest(status=status):
                service = await self._idle_process(with_job=True)
                problem = json.dumps({
                    "type": "urn:nmr-api:problem:" + code.replace("_", "-"),
                    "title": "Fixture discovery refusal", "status": status,
                    "instance": "urn:nmr-api:request:fixture", "request_id": "request:fixture",
                    "code": code, "detail": "Fixture refusal before any work starts",
                }).encode()
                refusal = HttpResponse(status, (
                    (b"content-type", b"application/problem+json"), (b"cache-control", b"no-store"),
                    (b"nmr-api-topology", b"web"), (b"x-request-id", b"request:fixture"),
                ), problem)
                exchange = service.api._transport.exchange
                exchanges = []

                async def unavailable_once(request, *, maximum_bytes, owner):
                    exchanges.append(request)
                    if len(exchanges) == 1:
                        return refusal
                    return await exchange(request, maximum_bytes=maximum_bytes, owner=owner)

                with patch("nmrpeak_provider.provider_process.monotonic", return_value=100) as now, \
                     patch.object(service.api._transport, "exchange", side_effect=unavailable_once), \
                     patch.object(service, "_notice"):
                    self.assertIsNone(await service._select(service.lanes[0]))
                    self.assertIsNone(await service._select(service.lanes[1]))
                    self.assertEqual(len(exchanges), 1)
                    self.assertFalse(service.api._transport.api.started)
                    now.return_value += service.policy.feed_interval_seconds
                    self.assertIsNone(await service._select(service.lanes[1]))
                    self.assertEqual(len(exchanges), 2)
                    self.assertIsNotNone(await service._select(service.lanes[0]))
                    self.assertTrue(all(lane.available for lane in service.lanes))
                    self.assertFalse(service.api._transport.api.started)
                await service.api.retire(owner=service)

    async def test_hello_respects_server_retry_after(self):
        service = await self._idle_process()
        failure = ApiFailure("hello", "rate limited", response=SimpleNamespace(
            status=429, headers=((b"retry-after", b"30"),)))
        with patch.object(service.publisher.api, "publish_hello", AsyncMock(side_effect=[failure, None])), \
             patch.object(service.publisher.api, "retire", AsyncMock()), \
             patch.object(service.publisher.api, "can_refresh_hello", return_value=True), \
             patch.object(service, "_notice"), patch.object(service.publisher, "pause", AsyncMock()) as pause:
            await service.publisher.refresh()
            pause.assert_awaited_once_with(30)

    async def test_startup_does_not_read_outbox_inventory(self):
        service = await self._idle_process()
        ready = Mock(side_effect=service.request_stop)
        with patch.object(service.delivery, "pending", AsyncMock(side_effect=AssertionError("push-only intake"))):
            await asyncio.wait_for(service.run(on_ready=ready, on_unready=Mock()), 5)
        ready.assert_called_once()
        self.assertTrue(service.shutdown_ready)

    async def test_job_discovery_does_not_read_outbox_inventory(self):
        service = await self._idle_process()
        with patch.object(service.delivery, "pending", AsyncMock(side_effect=AssertionError("push-only intake"))):
            self.assertIsNone(await service._select(service.lanes[0]))
        await service.api.retire(owner=service)

    async def test_duplicate_selection_settles_without_starting_another_attempt(self):
        service = await self._idle_process(with_job=True)
        lane = service.lanes[0]
        selection = await service._select(lane)
        pending, _instructions = selection
        owner = Mock()
        claim = service._claims.claim_live(pending, lifecycle_owner=owner,
                                          maximum_terminal_bytes=131072)

        async def stop_after_retry(_seconds):
            service.request_stop()

        try:
            with patch.object(service, "_select", AsyncMock(side_effect=[selection, None])) as select, \
                 patch.object(service, "_pause", side_effect=stop_after_retry):
                await asyncio.wait_for(service._lane_loop(lane), 5)
            self.assertEqual(select.await_count, 1)
            self.assertTrue(lane.controller.shutdown_ready)
            self.assertIsNone(lane.controller.operation)
            self.assertTrue(service._claims.owns_job(pending.scope, pending.input.job_ref))
        finally:
            claim.release(owner=owner)
            await service.api.retire(owner=service)

    async def test_full_live_claims_settle_selection_without_starting_an_attempt(self):
        service = await self._idle_process(with_job=True)
        lane = service.lanes[0]
        selection = await service._select(lane)
        pending, _instructions = selection
        service._claims = AttemptClaims.live(limits=LiveAttemptLimits(1, 262144, 131072))
        occupied = replace(pending, input=replace(pending.input, job_ref="job:occupied"),
                           body=start_body("job:occupied", "nmrpeak-provider.v1:" + "a" * 64))
        owner = Mock()
        claim = service._claims.claim_live(occupied, lifecycle_owner=owner,
                                          maximum_terminal_bytes=131072)

        async def stop_after_retry(_seconds):
            service.request_stop()

        try:
            with patch.object(service, "_select", AsyncMock(side_effect=[selection, None])) as select, \
                 patch.object(service, "_pause", side_effect=stop_after_retry):
                await asyncio.wait_for(service._lane_loop(lane), 5)
            self.assertEqual(select.await_count, 1)
            self.assertTrue(lane.controller.shutdown_ready)
            self.assertIsNone(lane.controller.operation)
            self.assertFalse(service._claims.owns_job(pending.scope, pending.input.job_ref))
        finally:
            claim.release(owner=owner)
            await service.api.retire(owner=service)

    async def test_started_validation_can_finish_after_model_window(self):
        from tests.unit.test_analysis_session import admission, phase_reporter
        from tests.unit.test_shared_interpreter_adapter import Factory, reply as model_reply

        hf, runner, channel, _ = await self.enterAsyncContext(scientific_lane("hf", validate_seconds=2))
        model = Factory("fixture", model_reply("submit_interpretation", {"value": HF_VALUE}))
        with patch("nmrpeak_provider.input_interpreter.endpoint_factories", return_value=(model,)):
            configured = InputInterpreter((SimpleNamespace(configuration_id="fixture", api_key="fixture-only"),),
                                          InterpreterPolicy(interpretation_timeout_seconds=0.1))
        session = NmrpeakAnalysisSession(hf, runner, configured)
        acknowledged, instructions = admission(hf, b"Interpret these peaks.")
        (channel / "block_prepare").touch()
        task = asyncio.create_task(session.prepare(acknowledged, instructions, report_condition=phase_reporter()))
        try:
            await wait_for_call(channel, "prepared")
            await asyncio.sleep(0.2)
            self.assertFalse(task.done())
            self.assertEqual(calls(channel, "generated"), [])
        finally:
            (channel / "release_prepare").touch()
        prepared = await asyncio.wait_for(task, 2)
        self.assertIs(type(prepared), PreparedAnalysis)
        self.assertEqual(calls(channel, "prepared"), ["prepared"])
        self.assertEqual(calls(channel, "generated"), [])
        await session.retire()

    async def test_stop_after_controller_check_prevents_first_generation_submission(self):
        await self._withdraw_after_encoded_preparation(expires=False)

    async def test_observation_gap_after_encoded_preparation_prevents_generation(self):
        await self._withdraw_after_encoded_preparation(expires=True)

    async def _withdraw_after_encoded_preparation(self, *, expires):
        hf, hf_runner, witness, _ = await self.enterAsyncContext(scientific_lane("hf"))
        chf, chf_runner, _, _ = await self.enterAsyncContext(scientific_lane("chf"))
        api = SharedApi({"job:hf": (hf.generation.analysis_kind_ref, canonical_json_bytes(HF_VALUE))})
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "state").mkdir(mode=0o700)
        (root / "ipc").mkdir(mode=0o700)
        endpoint = DeliveryEndpoint(api.origin, api.provider_ref, root / "ipc/report.sock")
        queue = DeliveryQueue(root / "state", limits=QueueLimits(4, 1048576, 4, 1048576))
        inbox = DeliveryInbox(queue, (endpoint,), request_seconds=2, on_accepted=Mock(),
                              on_failure=Mock(), binding_status=lambda _endpoint: {"state": "inbox_only"})
        await inbox.start()
        service = ProviderProcess(
            lanes=tuple(
                ProviderLane(generation, "/unused/session.sock",
                             AnalysisOffering(generation.generation.analysis_kind_ref, "Fixture offering"), offering=science)
                for generation, science in ((hf, hf_runner), (chf, chf_runner))
            ), interpreter=interpreter(),
            new_api=api.new_api,
            new_delivery=lambda: DeliveryClient(endpoint, exchange_seconds=2, retirement_seconds=0.2),
            policy=ProviderProcessPolicy(0.01, 60, 0.2, 20, ObservationPolicy(0.01, 0.1 if expires else 1, 30), "partial"),
            announcement=ProviderAnnouncement("NMRPeak", "Stop fixture"),
        )
        original_execute = NmrpeakAnalysisSession.execute
        entered = asyncio.Event()

        async def stop_before_submission(session, prepared, *, report_condition):
            self.assertTrue((witness / "prepared").exists())
            entered.set()
            if expires:
                await asyncio.Event().wait()
            service._scientific_stopping.set()
            return await original_execute(session, prepared, report_condition=report_condition)

        original_exchange = ApiTransport.exchange

        async def unavailable_after_preparation(transport, request, *, maximum_bytes, owner=None):
            if expires and entered.is_set() and request.method == "GET" and "/execution-attempts/" in request.url.path:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as interruption:
                    transport.last_failure = ExchangeFailed("Fixture read cancelled", primary=interruption)
                    raise
            return await original_exchange(transport, request, maximum_bytes=maximum_bytes, owner=owner)

        try:
            with patch.object(NmrpeakAnalysisSession, "execute", stop_before_submission), \
                 patch.object(ApiTransport, "exchange", unavailable_after_preparation):
                with self.assertRaises(BaseExceptionGroup) as caught:
                    await asyncio.wait_for(service.run(on_ready=Mock(), on_unready=Mock()), 10)
            self.assertTrue(entered.is_set())
            controller = service.lanes[0].controller
            self.assertIsNotNone(caught.exception.subgroup(lambda error: error is controller.last_failure))
            if expires:
                self.assertIsInstance(controller.last_failure.cause.cause, ObservationGapExpired)
            else:
                self.assertIsInstance(controller.operation.last_failure.cause, ExecutionStopRequested)
            self.assertTrue((witness / "prepared").exists())
            self.assertFalse((witness / "generated").exists())
            self.assertTrue(hf_runner.available)
            self.assertFalse(queue.inventory(api.origin, api.provider_ref))
            self.assertFalse(any(path.endswith(("/complete", "/fail")) for _, path, _ in api.calls))
        finally:
            await inbox.close()
            queue.close()

    async def test_stop_after_result_records_suppression_and_finishes_shutdown(self):
        await self._stop_after_result(refuse_suppression=False)

    async def test_refused_suppression_retains_resources_until_original_disposition_completes(self):
        await self._stop_after_result(refuse_suppression=True)

    async def test_suppression_failure_preserves_evidence_until_original_disposition_completes(self):
        await self._stop_after_result(refuse_suppression=True, unexpected=True)

    async def _stop_after_result(self, *, refuse_suppression, unexpected=False):
        hf, hf_runner, channel, _ = await self.enterAsyncContext(scientific_lane("hf"))
        chf, chf_runner, _, _ = await self.enterAsyncContext(scientific_lane("chf"))
        api = SharedApi({"job:hf": (hf.generation.analysis_kind_ref, canonical_json_bytes(HF_VALUE))})
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "state").mkdir(mode=0o700)
        (root / "ipc").mkdir(mode=0o700)
        endpoint = DeliveryEndpoint(api.origin, api.provider_ref, root / "ipc/report.sock")
        queue = DeliveryQueue(root / "state", limits=QueueLimits(4, 1048576, 4, 1048576))
        inbox = DeliveryInbox(queue, (endpoint,), request_seconds=2, on_accepted=Mock(),
                              on_failure=Mock(), binding_status=lambda _endpoint: {"state": "inbox_only"})
        await inbox.start()
        service = ProviderProcess(
            lanes=tuple(
                ProviderLane(generation, "/unused/session.sock",
                             AnalysisOffering(generation.generation.analysis_kind_ref, "Fixture offering"), offering=science)
                for generation, science in ((hf, hf_runner), (chf, chf_runner))
            ), interpreter=interpreter(),
            new_api=api.new_api,
            new_delivery=lambda: DeliveryClient(endpoint, exchange_seconds=2, retirement_seconds=0.2),
            policy=ProviderProcessPolicy(0.01, 60, 0.2, 20, ObservationPolicy(0.01, 1, 30), "partial"),
            announcement=ProviderAnnouncement("NMRPeak", "Stop fixture"),
        )
        original_execute = NmrpeakAnalysisSession.execute
        disposition_refused = asyncio.Event()
        allow_disposition = asyncio.Event()
        original_disposition = AttemptExecutor.retain_suppressed_disposition

        async def stop_after_result(session, prepared, *, report_condition):
            result = await original_execute(session, prepared, report_condition=report_condition)
            service._scientific_stopping.set()
            return result

        try:
            refusal = (RuntimeError("Fixture disposition failure") if unexpected
                       else ExecutionRefused("Fixture refuses suppression"))

            async def gated_disposition(executor):
                if not allow_disposition.is_set():
                    disposition_refused.set()
                    raise refusal
                return await original_disposition(executor)

            disposition = (patch.object(AttemptExecutor, "retain_suppressed_disposition", gated_disposition)
                           if refuse_suppression else nullcontext())
            with patch.object(NmrpeakAnalysisSession, "execute", stop_after_result), disposition, \
                    patch.object(service.delivery, "retire", wraps=service.delivery.retire) as retire_shared:
                shutdown = asyncio.create_task(service.run(on_ready=Mock(), on_unready=Mock()))
                try:
                    if refuse_suppression:
                        await asyncio.wait_for(disposition_refused.wait(), 5)
                        self.assertFalse(shutdown.done())
                        self.assertFalse(service.shutdown_ready)
                        self.assertIn(service.lanes[0].controller, service._claims.live_owners())
                        retire_shared.assert_not_awaited()
                        allow_disposition.set()
                    with self.assertRaises(BaseExceptionGroup) as caught:
                        await asyncio.wait_for(shutdown, 10)
                finally:
                    allow_disposition.set()
                    await asyncio.gather(shutdown, return_exceptions=True)
            controller = service.lanes[0].controller
            self.assertTrue(calls(channel, "generated"))
            self.assertIsNotNone(caught.exception.subgroup(lambda error: error is controller.last_failure))
            if refuse_suppression:
                self.assertIsNotNone(caught.exception.subgroup(lambda error: error is refusal))
            _, unexpected = caught.exception.split(
                lambda error: (error is controller.last_failure) or (refuse_suppression and error is refusal))
            self.assertIsNone(unexpected)
            self.assertIsInstance(controller.operation._checkpoint, SuppressedCheckpoint)
            self.assertTrue(service.shutdown_ready)
            self.assertFalse(service._claims.live_owners())
            self.assertFalse(queue.inventory(api.origin, api.provider_ref))
            self.assertFalse(any(path.endswith(("/complete", "/fail")) for _, path, _ in api.calls))
        finally:
            await inbox.close()
            queue.close()

    async def test_unconfirmed_generation_retains_its_claim_while_sibling_completes(self):
        for index in (0, 1):
            with self.subTest(unconfirmed_lane=index):
                await self._unconfirmed_generation(index, shared_cleanup_failure=False)

    async def test_unconfirmed_generation_does_not_hide_shared_delivery_retirement_failure(self):
        await self._unconfirmed_generation(0, shared_cleanup_failure=True)

    async def test_unresponsive_process_channel_retains_attempt_while_sibling_completes(self):
        for index in (0, 1):
            with self.subTest(unresponsive_lane=index):
                await self._unconfirmed_generation(index, shared_cleanup_failure=False, stopped_worker=True)

    async def _unconfirmed_generation(self, index, *, shared_cleanup_failure, stopped_worker=False):
        service = await self._idle_process()
        failed, healthy = service.lanes[index], service.lanes[1 - index]
        failed.offering.deadlines = replace(failed.offering.deadlines,
                                           generate_seconds=30 if stopped_worker else 0.05)
        channel = failed.offering.witness
        (channel / "block_generate").touch()
        backend = service.api._transport.api
        value = HF_VALUE if index == 0 else VALUE
        backend.inputs["job:unconfirmed"] = (failed.generation.generation.analysis_kind_ref,
                                            canonical_json_bytes(value))
        root = service.delivery.endpoint.socket_path.parent
        (root / "state").mkdir(mode=0o700)
        queue = DeliveryQueue(root / "state", limits=QueueLimits(4, 1048576, 4, 1048576))
        inbox = DeliveryInbox(queue, (service.delivery.endpoint,), request_seconds=2,
                              on_accepted=Mock(), on_failure=Mock(),
                              binding_status=lambda _endpoint: {"state": "inbox_only"})
        await inbox.start()
        wait_for_science = NmrpeakAnalysisSession._wait_for_science
        cleanup_failure = OSError("fixture independent shared delivery retirement failure")

        async def observe_original(owner, operation):
            try:
                return await wait_for_science(owner, operation)
            finally:
                if owner.offering is failed.offering and owner._phase == "running":
                    (channel / "release_generate").touch()

        async def wait_until(predicate):
            async with asyncio.timeout(22 if stopped_worker else 5):
                while not predicate():
                    if original.done():
                        await original
                        self.fail("Provider exited before unrelated work completed")
                    await asyncio.sleep(0.01)

        original = None
        descriptor = None
        try:
            with patch.object(NmrpeakAnalysisSession, "_wait_for_science", observe_original):
                original = asyncio.create_task(service.run(on_ready=Mock(), on_unready=Mock()))
                await wait_for_call(channel, "generated")
                if stopped_worker:
                    pid = failed.offering.host.process_id
                    descriptor = os.pidfd_open(pid)
                    signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                    async with asyncio.timeout(1):
                        while Path(f"/proc/{pid}/stat").read_text().rsplit(')', 1)[1].split()[0] != 'T':
                            await asyncio.sleep(0.001)
                controller = failed.controller
                if shared_cleanup_failure:
                    controller.operation.delivery.retire = AsyncMock(side_effect=cleanup_failure)
                    with self.assertRaises(BaseExceptionGroup) as caught:
                        await asyncio.wait_for(asyncio.shield(original), 5)
                    self.assertIsNotNone(caught.exception.subgroup(lambda cause: cause is controller.last_failure))
                    self.assertIn(cleanup_failure, controller.last_failure.cause.cleanup_failures)
                    self.assertTrue(service._stop.is_set())
                    self.assertFalse(queue.inventory(backend.origin, backend.provider_ref))
                else:
                    await wait_until(lambda: controller.last_failure is not None and controller.shutdown_ready)
                    retained = controller.last_failure
                    self.assertIs(type(retained.cause.cause), AnalysisOutcomeUnresolved)
                    self.assertIn(controller, service._claims.live_owners())
                    self.assertTrue(failed.offering.retirement_confirmed)
                    value = VALUE if index == 0 else HF_VALUE
                    backend.inputs["job:healthy"] = (healthy.generation.generation.analysis_kind_ref,
                                                     canonical_json_bytes(value))
                    await wait_until(lambda: len(queue.inventory(backend.origin, backend.provider_ref)) == 1)
                    self.assertIs(failed.controller, controller)
                    self.assertIs(controller.last_failure, retained)
                    self.assertIn(controller, service._claims.live_owners())
                    self.assertEqual(calls(channel, "generated"), ["generated"])
                    self.assertEqual(calls(healthy.offering.witness, "generated"), ["generated"])
                    item, = queue.inventory(backend.origin, backend.provider_ref)
                    self.assertEqual(item["job_ref"], "job:healthy")
                    self.assertFalse(service._stop.is_set())
                    service.request_stop()
                    with self.assertRaises(BaseExceptionGroup) as caught:
                        await asyncio.wait_for(asyncio.shield(original), 5)
                    retained_failure, unexpected = caught.exception.split(lambda cause: cause is retained)
                    self.assertIsNotNone(retained_failure)
                    self.assertIsNone(unexpected)
                    self.assertTrue(service.shutdown_ready)
        finally:
            service.request_stop()
            (channel / "release_generate").touch()
            if descriptor is not None:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                finally:
                    os.close(descriptor)
            try:
                if original is not None and not original.done():
                    await asyncio.wait_for(original, 5)
            finally:
                await inbox.close()
                queue.close()

    async def test_stop_before_run_performs_no_inventory_or_hello_exchange(self):
        service = await self._idle_process()
        ready = Mock()
        with patch.object(service.delivery, "pending", new=AsyncMock()) as pending, \
                patch.object(service.publisher, "refresh", new=AsyncMock()) as announce:
            service.request_stop()
            await service.run(on_ready=ready, on_unready=Mock())
        pending.assert_not_awaited()
        announce.assert_not_awaited()
        ready.assert_not_called()
        self.assertTrue(service.shutdown_ready)

    async def test_stop_during_announcement_does_not_start_lanes(self):
        service = await self._idle_process()
        ready = Mock()

        async def announce():
            service.request_stop()

        with patch.object(service.publisher, "refresh", side_effect=announce) as called:
            await service.run(on_ready=ready, on_unready=Mock())
        called.assert_awaited_once()
        ready.assert_not_called()
        self.assertTrue(service.shutdown_ready)

    async def _idle_process(self, *, with_job=False):
        hf, hf_runner, _, _ = await self.enterAsyncContext(scientific_lane("hf"))
        chf, chf_runner, _, _ = await self.enterAsyncContext(scientific_lane("chf"))
        api = SharedApi({"job:hf": (hf.generation.analysis_kind_ref, canonical_json_bytes(HF_VALUE))}
                        if with_job else {})
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        endpoint = DeliveryEndpoint(api.origin, api.provider_ref, root / "report.sock")
        return ProviderProcess(
            lanes=tuple(
                ProviderLane(generation, "/unused/session.sock",
                             AnalysisOffering(generation.generation.analysis_kind_ref, "Fixture offering"), offering=science)
                for generation, science in ((hf, hf_runner), (chf, chf_runner))
            ), interpreter=interpreter(),
            new_api=api.new_api,
            new_delivery=lambda: DeliveryClient(endpoint, exchange_seconds=2, retirement_seconds=0.2),
            policy=ProviderProcessPolicy(0.01, 60, 0.2, 20, ObservationPolicy(0.01, 1, 30), "partial"),
            announcement=ProviderAnnouncement("NMRPeak", "Idle fixture"),
        )

    async def test_fatal_client_cleanup_does_not_skip_independent_owners(self):
        service = await self._idle_process()
        failure = BaseExceptionGroup("Original API retirement failed", [SystemExit(7)])
        hello, delivery = service.publisher.api.retire, service.delivery.retire
        events = []

        async def broken(*, owner):
            events.append("api")
            raise failure

        async def retire_hello(*, owner):
            events.append("hello")
            await hello(owner=owner)

        async def retire_delivery():
            events.append("delivery")
            await delivery()

        with patch.object(service.api, "retire", broken), \
             patch.object(service.publisher.api, "retire", retire_hello), \
             patch.object(service.delivery, "retire", retire_delivery):
            with self.assertRaises(BaseExceptionGroup) as caught:
                await service._drain()
        self.assertEqual(events, ["api", "hello", "delivery"])
        self.assertIn(failure, caught.exception.exceptions)
        self.assertTrue(service.shutdown_ready)

    async def test_independent_cleanup_failure_retains_the_primary_failure(self):
        service = await self._idle_process()
        primary = RuntimeError("Original provider announcement failure")
        cleanup = BaseExceptionGroup("Independent API cleanup failure", [SystemExit(7)])
        with patch.object(service.publisher, "refresh", AsyncMock(side_effect=primary)), \
             patch.object(service.api, "retire", AsyncMock(side_effect=cleanup)):
            with self.assertRaises(BaseExceptionGroup) as caught:
                await service.run(on_ready=Mock(), on_unready=Mock())
        self.assertIs(caught.exception.exceptions[0], primary)
        self.assertTrue(service.shutdown_ready)

    async def test_stop_during_both_lanes_hands_off_their_original_exact_results(self):
        await self._two_lane_stop(fill_queue=False)

    async def test_delivery_backpressure_retains_both_original_reports_until_space_is_available(self):
        await self._two_lane_stop(fill_queue=True)

    async def test_unavailable_delivery_retains_both_original_reports_until_reachable(self):
        await self._two_lane_stop(fill_queue=False, unavailable=True)

    async def test_lost_acceptance_reply_replays_the_original_shared_handoff(self):
        await self._two_lane_stop(fill_queue=False, lost_ack=True)

    async def _two_lane_stop(self, *, fill_queue, unavailable=False, lost_ack=False):
        hf, hf_runner, hf_channel, _ = await self.enterAsyncContext(scientific_lane("hf"))
        chf, chf_runner, chf_channel, _ = await self.enterAsyncContext(scientific_lane("chf"))
        api = SharedApi({"job:hf": (hf.generation.analysis_kind_ref, canonical_json_bytes(HF_VALUE)),
                         "job:chf": (chf.generation.analysis_kind_ref, canonical_json_bytes(VALUE))})
        for witness in (hf_channel, chf_channel):
            (witness / "block_generate").touch()

        def release_science():
            for witness in (hf_channel, chf_channel):
                (witness / "release_generate").touch()
        accepted = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "state").mkdir(mode=0o700)
            (root / "ipc").mkdir(mode=0o700)
            endpoint = DeliveryEndpoint(api.origin, api.provider_ref, root / "ipc/http.sock")
            queue = DeliveryQueue(root / "state", limits=QueueLimits(4, 1048576, 4, 1048576))
            fields = {"origin": api.origin, "profile": "run", "topology": "web",
                      "provider_ref": api.provider_ref, "credential_file": "/fixture/credential",
                      "exchange_seconds": 2, "retirement_seconds": 0.2}
            credential = credential_bytes(api.identity.private_key)
            _, _, publication = api_settings_with_material(fields, lambda *_args, **_kwargs: credential)

            def on_accepted(_endpoint):
                accepted.append(True)

            inbox = SharedDeliveryInbox(queue, SharedDeliverySocket(endpoint.socket_path, None), request_seconds=2,
                                        on_accepted=on_accepted, on_failure=Mock())
            original_respond = inbox._respond
            replies_lost = []
            async def respond(connection, writer, status, document):
                if lost_ack and status == 200 and not replies_lost:
                    replies_lost.append(True)
                    writer.transport.abort()
                    return
                await original_respond(connection, writer, status, document)
            inbox._respond = respond
            await inbox.start()
            try:
                policy = ProviderProcessPolicy(0.01, 60, 0.2, 20, ObservationPolicy(0.01, 1, 30), "partial")
                ready = Mock()
                service = ProviderProcess(
                    lanes=tuple(
                        ProviderLane(generation, "/unused/session.sock",
                                     AnalysisOffering(generation.generation.analysis_kind_ref, "Fixture offering"), offering=science)
                        for generation, science in ((hf, hf_runner), (chf, chf_runner))
                    ),
                    interpreter=interpreter(), new_api=api.new_api,
                    new_delivery=lambda: SharedDeliveryClient(endpoint, publication, exchange_seconds=2,
                                                               retirement_seconds=0.2),
                    policy=policy, announcement=ProviderAnnouncement("NMRPeak", "Scientific fixture"),
                )
                pressure = asyncio.Event()
                fillers = []
                retry = service._delivery_retry

                def retain_pressure(lane, cause):
                    self.assertIsInstance(cause, DeliveryUnavailable if (unavailable or lost_ack) else DeliveryFull)
                    retry(lane, cause)
                    if len(service._delivery_waiters) == 2:
                        pressure.set()

                with patch.object(service, '_delivery_retry', side_effect=retain_pressure):
                    original = asyncio.create_task(service.run(on_ready=ready, on_unready=Mock()))
                    try:
                        await asyncio.gather(wait_for_call(hf_channel, "generated"),
                                             wait_for_call(chf_channel, "generated"))
                        if fill_queue:
                            for index in range(4):
                                reference = 'execution_attempt:sha256:' + str(index)*64
                                item = DeliveryOutcome(api.origin, api.provider_ref, f'job:filler{index}',
                                    reference, TerminalOperation.FAIL, fail_body(reference, 'fixture_failure', 'Fixture retained report.'))
                                queue.enqueue(item)
                                fillers.append(item)
                        if unavailable:
                            await inbox.close()
                        if fill_queue or unavailable:
                            release_science()
                            await asyncio.wait_for(pressure.wait(), 2)
                            self.assertEqual(len(api.started), 2)
                            self.assertEqual(len(service._claims.live_owners()), 2)
                            self.assertTrue(service._admission_paused.is_set())
                            self.assertTrue(hf_runner.available and chf_runner.available)
                        service.request_stop()
                        self.assertFalse(original.done())
                    finally:
                        service.request_stop()
                        release_science()
                        if fill_queue:
                            for item in fillers:
                                queue.remove_published(item)
                        if unavailable:
                            await inbox.start()
                        try:
                            await asyncio.wait_for(original, 5)
                        except BaseException as failure:
                            failure.add_note(f"HF withdrawal: {hf_runner.withdrawal_cause!r}")
                            failure.add_note(f"CHF withdrawal: {chf_runner.withdrawal_cause!r}")
                            raise
                ready.assert_called_once()
                self.assertEqual(bool(replies_lost), lost_ack)
                self.assertEqual(len(api.started), 2)
                self.assertEqual(len(queue.inventory(api.origin, api.provider_ref)), 2)
                for lane in (hf, chf):
                    handoff = queue.next_pending_handoff(api.origin, api.provider_ref)
                    self.assertEqual(handoff.publication.credential_bytes, credential)
                    item = handoff.outcome
                    import json
                    document = json.loads(item.body)
                    selected = hf if item.job_ref == "job:hf" else chf
                    self.assertEqual(b64decode(document["canonical_result_base64"]),
                                     canonical_result_bytes(["CCO"], selected.result_facts))
                    queue.remove_published(item)
                self.assertFalse(any(path.endswith(("/complete", "/fail")) for _, path, _ in api.calls))
                self.assertTrue(service.shutdown_ready)
            finally:
                await inbox.close()
                queue.close()
                await hf_runner.retire()
                await chf_runner.retire()
