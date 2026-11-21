"""Compose the shared lifecycle and delivery owners for the two NMR lanes."""

import asyncio
from dataclasses import dataclass
import logging
import secrets
from time import monotonic

from provider_core.api import ApiFailure
from provider_core.analysis import AnalysisFailure, AnalysisOutcomeUnresolved, AnalysisSuccess
from provider_core.attempt_record import RecoveryScope, StartPending
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.controller import AttemptController, ControllerFailed, LiveStartPolicy
from provider_core.task_boundary import contain_task_exit
from provider_core.type_requirements import require_type
from provider_core.diagnostics import failure_evidence
from provider_core.execution import AttemptExecutor, ConditionRecovery, ExecutionFailed, ExecutionRefused, ObservationRecovery
from provider_core.ownership import AttemptClaims, LiveAttemptLimits, LiveCapacityFull, OwnershipRefused
from provider_core.producer_checkpoint import DeliveryAcceptedCheckpoint

from .provider_diagnostics import describe_nmrpeak_failure

from .analysis_session import NmrpeakAnalysisSession
from .canonical_json import canonical_json_bytes
from .provider_config import ProviderProcessPolicy
from .provider_events import bounded_exception_type
from .run_generation import run_generation_fingerprint


_LOG = logging.getLogger(__name__)
# NMR results are at most 65536 bytes before the SDK's base64 envelope.
MAXIMUM_TERMINAL_BYTES = 131072


@dataclass(frozen=True, slots=True)
class ProviderAnnouncement:
    display_name: str
    description: str
    analysis_offerings: tuple


@dataclass(slots=True)
class ProviderLane:
    """Retain one generation from startup through its original Attempt owners."""
    generation: object
    offering: object | None = None
    startup_failure: Exception | None = None
    controller: AttemptController | None = None
    cursor: str | None = None

    @property
    def available(self):
        return self.offering is not None and self.offering.available


class ProviderProcess:
    """Keep loaded science owners while SDK controllers own each live Attempt."""

    def __init__(self, *, lanes, interpreter,
                 new_api, new_delivery, policy, announcement):
        require_type(policy, ProviderProcessPolicy)
        self.policy, self.announcement, self.interpreter = policy, announcement, interpreter
        self._new_api, self._new_delivery = new_api, new_delivery
        self.api, self.hello_api, self.delivery = new_api(), new_api(), new_delivery()
        self.lanes = lanes
        for lane in self.lanes:
            if lane.offering is not None and lane.offering.result_facts != lane.generation.result_facts:
                raise ValueError("Provider lane and scientific offering belong to different generations")
        provider_ref = self.lanes[0].generation.generation.provider_ref
        if (any(lane.generation.generation.provider_ref != provider_ref for lane in self.lanes)
                or self.delivery.endpoint.provider_ref != provider_ref
                or self.delivery.endpoint.api_origin != self.api.origin):
            raise ValueError("Provider lanes, API and delivery must share one provider binding")
        self._claims = AttemptClaims.live(limits=LiveAttemptLimits(2, 262144, 2 * MAXIMUM_TERMINAL_BYTES))
        self._admission = asyncio.Lock()
        self._discovery_not_before = 0.0
        self._admission_paused = asyncio.Event()
        self._delivery_waiters = set()
        self._stop = asyncio.Event()
        self._scientific_stopping = asyncio.Event()
        self._state = "new"
        self._shutdown_not_after = None
        self._announced_offerings = None
        self.diagnostic_failure = None

    def _controllers(self):
        return tuple(dict.fromkeys((*self._claims.live_owners(), *(
            lane.controller for lane in self.lanes if lane.controller is not None))))

    @property
    def shutdown_ready(self):
        return (self._state == "stopped" and all(owner.shutdown_ready for owner in self._controllers())
                and self.api.retirement_confirmed and self.hello_api.retirement_confirmed
                and self.delivery.retirement_confirmed)

    def request_stop(self):
        """Stop admission while existing scientific/report drivers drain."""
        self._admission_paused.set()
        self._stop.set()

    async def run(self, *, on_ready, on_unready):
        if self._state != "new":
            raise ValueError("Provider process accepts only its original invocation")
        self._state = "running"
        primary = None
        try:
            if self._stop.is_set():
                return
            async with asyncio.TaskGroup() as tasks:
                for lane in self.lanes:
                    tasks.create_task(contain_task_exit(self._observe_offering_exit, lane))
                try:
                    await self._announce()
                except asyncio.CancelledError:
                    raise
                except BaseException as cause:
                    primary = cause
                    self._scientific_stopping.set()
                    self.request_stop()
                if not self._stop.is_set():
                    ready = bool(self._available_offerings())
                    if ready:
                        on_ready()
                    else:
                        on_unready()
                    tasks.create_task(contain_task_exit(self._lane_loop, self.lanes[0]))
                    tasks.create_task(contain_task_exit(self._lane_loop, self.lanes[1]))
                    tasks.create_task(contain_task_exit(self._hello_loop))
                    tasks.create_task(contain_task_exit(self._availability_loop, on_ready, on_unready, ready))
        except BaseException as cause:
            primary = (cause if primary is None else BaseExceptionGroup(
                "Provider announcement and independent observer failure", [primary, cause],
            ))
            self._scientific_stopping.set()
        finally:
            self.request_stop()
            self._state = "stopping"
            try:
                await self._drain()
            except BaseException as cleanup:
                if primary is not None and cleanup is not primary:
                    raise BaseExceptionGroup(
                        "Provider failure and independent shutdown failure", [primary, cleanup],
                    ) from None
                raise
        if primary is not None:
            raise primary

    async def _lane_loop(self, lane):
        while not self._stop.is_set():
            if not lane.available:
                # A sibling may still finish its original startup. Polling
                # eligibility never restarts a withdrawn allocation.
                await self._pause(self.policy.feed_interval_seconds)
                continue
            selected = await self._select(lane)
            if selected is None:
                await self._pause(max(self.policy.feed_interval_seconds, self._discovery_not_before - monotonic()))
                continue
            pending, instructions = selected
            session = NmrpeakAnalysisSession(lane.generation, lane.offering, self.interpreter)
            lane.controller = self._controller(lane, session, pending, instructions)
            try:
                result = await lane.controller.run(pending)
            except ControllerFailed as failure:
                duplicate = (type(failure.cause) is OwnershipRefused
                             and self._claims.owns_job(pending.scope, pending.input.job_ref))
                if (not lane.available and type(failure.cause) is ExecutionFailed
                        and type(failure.cause.cause) is AnalysisOutcomeUnresolved):
                    lane.controller.require_held_failure(pending, failure)
                    self._notice("Scientific completion remains unknown; this offering stays withdrawn", failure)
                elif await lane.controller.settle_revocation(failure) is not None:
                    pass
                elif failure.cleanup_failures or not (type(failure.cause) is LiveCapacityFull or duplicate):
                    raise
                else:
                    await lane.controller.settle()
                    await self._pause(self.policy.feed_interval_seconds)
            else:
                if type(result) is DeliveryAcceptedCheckpoint:
                    self._delivery_waiters.discard(lane.controller)
            finally:
                if session.diagnostic_failure is not None:
                    try:
                        _LOG.warning("Interpreter diagnostic reporting failed; exception_type=%s",
                                     bounded_exception_type(session.diagnostic_failure))
                    except Exception as diagnostic:
                        if self.diagnostic_failure is None:
                            self.diagnostic_failure = diagnostic

    def _controller(self, lane, session, pending, instructions):
        policy = self.policy
        return AttemptController.live(
            self._new_api(), self._claims, session, scope=pending.scope, stopping=self._scientific_stopping,
            admission_stopping=self._admission_paused,
            start_policy=LiveStartPolicy(policy.feed_interval_seconds, self._start_retry, self._start_recovered),
            maximum_terminal_bytes=MAXIMUM_TERMINAL_BYTES, preverified_input=instructions,
            allow_active_start_replay=True, delivery=self._new_delivery(),
            on_delivery_retry=lambda acknowledged, failure, seconds: self._delivery_retry(lane, failure),
            delivery_retry_initial_seconds=policy.feed_interval_seconds,
            delivery_retry_max_seconds=30,
            allowed_job_states=frozenset({"open"}),
            poll_seconds=policy.observation.poll_interval_seconds,
            task_settle_seconds=policy.forced_join_seconds,
            observation_recovery=ObservationRecovery(
                gap_seconds=policy.observation.gap_seconds,
                backoff_max_seconds=policy.observation.retry_max_seconds,
                on_retry=self._observation_retry, on_recovered=self._observation_recovered,
            ),
            condition_recovery=ConditionRecovery(
                window_seconds=policy.observation.gap_seconds,
                backoff_max_seconds=policy.observation.retry_max_seconds,
                on_retry=self._condition_retry, on_recovered=self._condition_recovered,
            ),
            on_unconfirmed_phase_progress=self._phase_unconfirmed,
        )

    async def _select(self, lane):
        async with self._admission:
            if self._stop.is_set() or not lane.available:
                return None
            if monotonic() < self._discovery_not_before:
                return None
            self._clear_delivery_pressure()
            if self._admission_paused.is_set():
                return None
            generation = lane.generation.generation
            scope = RecoveryScope(self.api.origin, generation.provider_ref,
                                  lane.generation.result_facts.identity.runner_ref,
                                  run_generation_fingerprint(generation))
            for _ in range(self.policy.inventory_maximum_pages):
                try:
                    page = await self.api.jobs(analysis_kind_ref=generation.analysis_kind_ref,
                                               has_provider_execution_attempt=False, limit=50,
                                               cursor=lane.cursor, owner=self)
                    lane.cursor = page.next_cursor
                    for job in page.jobs:
                        if (not generation.scope.contains(job.created_at)
                                or self._claims.owns_job(scope, job.input.job_ref)):
                            continue
                        instructions = await self.api.job_input(job.input,
                                                                analysis_kind_ref=generation.analysis_kind_ref,
                                                                owner=self)
                        if (self._stop.is_set() or self._admission_paused.is_set()
                                or not lane.available):
                            return None
                        if self.interpreter.prose_retry_seconds(instructions.specification_bytes) > 0:
                            # Keep this Job unstarted. Another Job on this page
                            # may have typed input that needs no prose service.
                            continue
                        # A new selection cannot replay an admission from a lost process.
                        key = "nmrpeak-provider.v1:" + secrets.token_hex(32)
                        return StartPending(scope, generation.analysis_kind_ref, job.input,
                                            start_body(job.input.job_ref, key)), instructions
                except ApiFailure as cause:
                    await self.api.retire(owner=self)
                    if not (self.api.can_retry_job_discovery(cause) or self.api.can_retry_read(cause)):
                        raise
                    retry_after = cause.retry_after_seconds
                    if retry_after is not None:
                        self._discovery_not_before = monotonic() + retry_after
                    self._notice("Job discovery temporarily unavailable", cause)
                    return None
                if lane.cursor is None:
                    return None
            return None

    def _delivery_retry(self, lane, cause):
        self._admission_paused.set()
        self._delivery_waiters.add(lane.controller)
        self._notice("Exact report remains with its original shared controller", cause)

    def _clear_delivery_pressure(self):
        for controller in tuple(self._delivery_waiters):
            operation = controller.operation
            if type(operation) is AttemptExecutor and operation.delivery_accepted:
                self._delivery_waiters.discard(controller)
        if not self._delivery_waiters and not self._stop.is_set():
            self._admission_paused.clear()

    def _available_offerings(self):
        kinds = {lane.generation.generation.analysis_kind_ref
                 for lane in self.lanes if lane.available}
        return tuple(offering for offering in self.announcement.analysis_offerings
                     if offering.analysis_kind_ref in kinds)

    async def _announce(self):
        while not self._stop.is_set():
            try:
                offerings = self._available_offerings()
                await self.hello_api.publish_hello(
                    provider_ref=self.lanes[0].generation.generation.provider_ref,
                    display_name=self.announcement.display_name, description=self.announcement.description,
                    analysis_offerings=offerings, owner=self,
                )
                self._announced_offerings = offerings
                return
            except ApiFailure as cause:
                await self.hello_api.retire(owner=self)
                if not self.hello_api.can_refresh_hello(cause):
                    raise
                self._notice("Provider Hello remains unconfirmed", cause)
                await self._pause(max(self.policy.feed_interval_seconds, cause.retry_after_seconds or 0))

    async def _availability_loop(self, on_ready, on_unready, ready):
        # Hello recovery may remain in network backoff. Local readiness must
        # still withdraw while those original publication duties are retained.
        while not await self._pause(self.policy.feed_interval_seconds):
            available = bool(self._available_offerings())
            if available != ready:
                (on_ready if available else on_unready)()
                ready = available

    async def _observe_offering_exit(self, lane):
        """Withdraw lost workers while the original Attempt owns its outcome."""
        while not self._stop.is_set():
            if not lane.available:
                await self._pause(self.policy.feed_interval_seconds)
                continue
            offering = lane.offering
            try:
                original_exit = await offering.host.observe_exit(wait_seconds=self.policy.feed_interval_seconds)
            except TimeoutError:
                continue
            except Exception as cause:
                offering.withdraw(cause)
            else:
                if original_exit is None:
                    offering.request_retirement()
                else:
                    offering.withdraw(original_exit)
            return

    async def _hello_loop(self):
        next_hello = monotonic() + self.policy.hello_interval_seconds
        while not await self._pause(min(self.policy.feed_interval_seconds,
                                        max(0, next_hello - monotonic()))):
            offerings = self._available_offerings()
            if offerings != self._announced_offerings or monotonic() >= next_hello:
                await self._announce()
                next_hello = monotonic() + self.policy.hello_interval_seconds

    async def _pause(self, seconds):
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            return False
        return True

    async def _drain(self):
        if self._shutdown_not_after is None:
            self._shutdown_not_after = monotonic() + self.policy.shutdown_drain_seconds
        controllers = self._controllers()
        blocked = set()
        failures = []
        for controller in controllers:
            controller.request_stop()
        for controller in controllers:
            try:
                await controller.join()
            except asyncio.CancelledError as cause:
                failures.append(cause)
            except BaseException as cause:
                self._notice("Original Attempt driver stopped with retained evidence", cause)
        while any(not controller.shutdown_ready and controller not in blocked for controller in controllers):
            for controller in controllers:
                if not controller.shutdown_ready and controller not in blocked:
                    operation = controller.operation
                    disposition_attempted = False
                    try:
                        if (type(operation) is AttemptExecutor and operation.work_settled
                                and operation.last_failure is not None
                                and type(operation.last_failure.outcome) in (AnalysisSuccess, AnalysisFailure)):
                            disposition_attempted = True
                            await operation.retain_suppressed_disposition()
                        await controller.settle()
                    except (ExecutionRefused, asyncio.CancelledError) as cause:
                        blocked.add(controller)
                        failures.append(cause)
                    except BaseException as cause:
                        self._notice("Original Attempt cleanup or report remains owned", cause)
                        if (disposition_attempted
                                or (type(cause) is ControllerFailed and cause.cleanup_failures)
                                or monotonic() >= self._shutdown_not_after):
                            blocked.add(controller)
                            failures.append(cause)
            if any(not controller.shutdown_ready and controller not in blocked for controller in controllers):
                try:
                    await asyncio.sleep(self.policy.feed_interval_seconds)
                except asyncio.CancelledError as cause:
                    blocked.update(controller for controller in controllers if not controller.shutdown_ready)
                    failures.append(cause)
                    break
        for retire in (lambda: self.api.retire(owner=self),
                       lambda: self.hello_api.retire(owner=self), self.delivery.retire):
            try:
                await retire()
            except BaseException as cause:
                failures.append(cause)
        if (not blocked and self.api.retirement_confirmed and self.hello_api.retirement_confirmed
                and self.delivery.retirement_confirmed):
            self._state = "stopped"
        if failures:
            raise BaseExceptionGroup("Provider shutdown retained owners or retirement failures", failures)

    def _notice(self, message, cause):
        try:
            evidence = failure_evidence(cause, describe_owner=describe_nmrpeak_failure, secrets=self.interpreter.diagnostic_secrets)
            _LOG.warning("%s; %s", message, canonical_json_bytes(evidence).decode("utf-8"))
        except Exception as diagnostic:
            if self.diagnostic_failure is None:
                self.diagnostic_failure = diagnostic

    def _start_retry(self, pending, failure, seconds):
        self._notice("Original live START remains unconfirmed", failure)

    def _start_recovered(self, acknowledged, failure):
        self._notice("Original live START acknowledgement recovered", failure)

    def _observation_retry(self, acknowledged, failure, seconds):
        self._notice("Attempt observation temporarily unavailable", failure)

    def _observation_recovered(self, acknowledged, failure):
        self._notice("Attempt observation recovered", failure)

    def _condition_retry(self, acknowledged, phase, condition, failure, seconds):
        self._notice("Current scientific condition remains unconfirmed", failure)

    def _condition_recovered(self, acknowledged, phase, condition, failure):
        self._notice("Current scientific condition confirmed", failure)

    def _phase_unconfirmed(self, acknowledged, phase, failure):
        self._notice("Scientific phase announcement remains unconfirmed", failure)
