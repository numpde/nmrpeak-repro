"""Exercise startup composition with real SDK children and checkpoint-free science."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from provider_core.api_config import api_settings_with_material
from provider_core.delivery_store import DeliveryQueue, QueueLimits
from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from nmrpeak_provider import provider_main
from nmrpeak_provider.canonical_json import canonical_json_bytes
from nmrpeak_provider.provider_config import ObservationPolicy, ProviderProcessPolicy
from nmrpeak_provider.provider_process import ProviderAnnouncement, ProviderLane, ProviderProcess
from nmrpeak_provider.provider_readiness import ProviderReadiness, is_provider_ready
from tests.fakes.interpreter_values import HF_VALUE, VALUE
from tests.fakes.scientific_service import scientific_lane
from tests.fakes.shared_api import ApiTransport, SharedApi
from tests.unit.test_analysis_session import calls, interpreter
from tests.unit.test_provider_startup_inputs import credential_bytes
from tests.unit.test_scientific_execution import DEADLINES


class StartupIsolationTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def service(self, index, marker, *, startup_policy="partial"):
        configured = []
        for selected, family in enumerate(("hf", "chf")):
            configured.append(await self.enterAsyncContext(scientific_lane(
                family, start=False, markers=(marker,) if selected == index else (),
            )))
        generations = tuple(record[0] for record in configured)
        offerings = tuple(record[1] for record in configured)
        api = SharedApi({f"job:{selected}": (lane.generation.analysis_kind_ref, canonical_json_bytes(value))
                         for selected, (lane, value) in enumerate(zip(generations, (HF_VALUE, VALUE)))})
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = root / "state"
        state.mkdir(mode=0o700)
        queue = DeliveryQueue(state, limits=QueueLimits(4, 1048576, 4, 1048576))
        socket = root / "handoff.sock"
        fields = {"origin": api.origin, "profile": "run", "topology": "web",
                  "provider_ref": api.provider_ref, "credential_file": "/fixture/credential",
                  "exchange_seconds": 2, "retirement_seconds": 0.2}
        _, _, publication = api_settings_with_material(
            fields, lambda *_args, **_kwargs: credential_bytes(api.identity.private_key))
        inbox = SharedDeliveryInbox(queue, SharedDeliverySocket(socket, None), request_seconds=2,
                                    on_accepted=Mock(), on_failure=Mock())
        await inbox.start()
        ready = root / "ready"
        readiness = ProviderReadiness.begin(ready)
        retained = SimpleNamespace(api=api, queue=queue, ready=ready, offerings=offerings,
                                   configured=configured, process=None, original=None)

        def construct(**arguments):
            retained.process = ProviderProcess(**arguments)
            return retained.process

        settings = SimpleNamespace(identity=api.identity, expected_topology="web", http=SimpleNamespace(
            new_transport=lambda: ApiTransport(api), exchange_seconds=2, retirement_seconds=0.2))
        policy = SimpleNamespace(runner=DEADLINES, process=ProviderProcessPolicy(
            0.01, 60, 2, 0.2, 20, ObservationPolicy(0.01, 1, 30), startup_policy))
        failures = []
        try:
            with patch.object(provider_main, "prepare_scientific_offering", side_effect=offerings), \
                 patch.object(provider_main, "ProviderProcess", side_effect=construct):
                retained.original = asyncio.create_task(provider_main._serve(
                    policy=policy, lanes=tuple(ProviderLane(generation, "/unused/session.sock",
                        AnalysisOffering(generation.generation.analysis_kind_ref, "Fixture offering"))
                        for generation in generations),
                    interpreter=interpreter(), settings=settings, provider_ref=api.provider_ref,
                    publication=publication, outbox_socket=socket,
                    announcement=ProviderAnnouncement("NMRPeak", "Startup fixture"),
                    readiness=readiness, identity_lock=Mock()))
                try:
                    yield retained
                except BaseException as cause:
                    failures.append(cause)
                finally:
                    try:
                        if retained.process is not None:
                            retained.process.request_stop()
                        elif not retained.original.done():
                            retained.original.cancel()
                        await asyncio.wait_for(asyncio.shield(retained.original), 10)
                    except BaseException as cause:
                        if all(cause is not earlier for earlier in failures):
                            failures.append(cause)
        except BaseException as cause:
            failures.append(cause)
        for close in (inbox.close,):
            try:
                await close()
            except BaseException as cause:
                failures.append(cause)
        for close in (readiness.close, queue.close):
            try:
                close()
            except BaseException as cause:
                failures.append(cause)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("Startup fixture body and independent cleanup failures", failures)

    async def wait_until(self, state, predicate):
        async with asyncio.timeout(5):
            while not predicate():
                if state.original.done():
                    await state.original
                    self.fail("Service exited before its startup observation")
                await asyncio.sleep(0.01)

    def announced(self, state, kinds):
        return any(path == "/provider/v1/hello" and
                   {entry["analysis_kind_ref"] for entry in body["analysis_offerings"]} == kinds
                   for _method, path, body in state.api.calls)

    async def test_failed_real_child_initialization_keeps_sibling_serving_in_both_directions(self):
        await self.failed_initialization("fail_initialization")

    async def test_grouped_child_initialization_failure_keeps_sibling_serving_in_both_directions(self):
        await self.failed_initialization("fail_initialization_group")

    async def failed_initialization(self, marker):
        for index in (0, 1):
            with self.subTest(failed=index):
                async with self.service(index, marker) as state:
                    await self.wait_until(state, lambda: state.process is not None and
                                          state.process.lanes[index].startup_failure is not None and
                                          len(state.queue.inventory(state.api.origin, state.api.provider_ref)) == 1)
                    failed, healthy = state.process.lanes[index], state.process.lanes[1 - index]
                    self.assertIs(failed.offering, state.offerings[index])
                    self.assertIs(failed.startup_failure, failed.offering.withdrawal_cause)
                    self.assertTrue(failed.offering.retirement_requested)
                    self.assertTrue(healthy.available)
                    self.assertTrue(is_provider_ready(state.ready))
                    self.assertEqual(set(state.api.started), {f"job:{1 - index}"})
                    self.assertTrue(self.announced(state, {healthy.generation.generation.analysis_kind_ref}))
                    self.assertFalse(calls(state.configured[index][2], "prepared"))
                    self.assertEqual(calls(state.configured[1 - index][2], "generated"), ["generated"])
                self.assertTrue(all(offering.retirement_confirmed for offering in state.offerings))

    async def test_first_ready_service_survives_until_original_sibling_startup_finishes(self):
        for index in (0, 1):
            with self.subTest(pending=index):
                async with self.service(index, "block_initialization") as state:
                    await self.wait_until(state, lambda: state.process is not None and
                                          len(state.queue.inventory(state.api.origin, state.api.provider_ref)) == 1)
                    pending, healthy = state.process.lanes[index], state.process.lanes[1 - index]
                    self.assertIs(pending.offering, state.offerings[index])
                    self.assertIsNone(pending.offering.hosted)
                    self.assertTrue(is_provider_ready(state.ready))
                    self.assertEqual(set(state.api.started), {f"job:{1 - index}"})
                    healthy.offering.withdraw(RuntimeError("fixture healthy offering withdrawn during peer startup"))
                    await self.wait_until(state, lambda: not is_provider_ready(state.ready) and self.announced(state, set()))
                    (state.configured[index][2] / "release_initialization").touch()
                    await self.wait_until(state, lambda: is_provider_ready(state.ready) and
                                          len(state.queue.inventory(state.api.origin, state.api.provider_ref)) == 2)
                    self.assertTrue(pending.available)
                    self.assertFalse(healthy.available)
                    self.assertTrue(self.announced(state, {pending.generation.generation.analysis_kind_ref}))
                    self.assertEqual(calls(state.configured[index][2], "loads"), ["loaded"])
                    self.assertEqual(calls(state.configured[index][2], "generated"), ["generated"])
                    self.assertFalse(state.process._stop.is_set())
                self.assertTrue(all(offering.retirement_confirmed for offering in state.offerings))

    async def test_all_policy_withholds_publication_and_retires_both_after_load_failure(self):
        for index in (0, 1):
            with self.subTest(failed=index):
                with self.assertRaises(ExceptionGroup):
                    async with self.service(index, "fail_initialization", startup_policy="all") as state:
                        try:
                            await asyncio.wait_for(asyncio.shield(state.original), 10)
                        finally:
                            self.assertIsNone(state.process)
                            self.assertFalse(is_provider_ready(state.ready))
                            self.assertEqual([], state.api.calls)
                            self.assertTrue(all(offering.retirement_confirmed for offering in state.offerings))
                            self.assertFalse(calls(state.configured[1 - index][2], "generated"))
