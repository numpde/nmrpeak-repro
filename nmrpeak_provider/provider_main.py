"""Compose SDK-owned Attempts and API I/O with the two loaded science lanes."""

import asyncio
import json
import logging
from pathlib import Path
import signal

from provider_core.provider_clients import ProviderClients
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.diagnostics import failure_evidence
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from .provider_diagnostics import describe_nmrpeak_failure

from .attempt_journal_store import AttemptJournalStateRejected, AttemptJournalStore
from .frozen_generation import load_frozen_generation
from .input_interpreter import INTERPRETER_CONFIG_DIRECTORY, InputInterpreter
from .openai_chat_interpreter import load_openai_chat_endpoint_specs
from .process_logging import configure_process_logging
from .product import NMRPEAK_PRODUCT
from .provider_config import (
    CHF_SOCKET_PATH, CONFIG_PATH, FROZEN_ROOT, HF_SOCKET_PATH, IDENTITY_LOCK_PATH,
    JOURNAL_PATH, ProviderConfigurationRejected,
)
from .provider_identity_lock import ProviderIdentityLock
from .provider_process import ProviderAnnouncement, ProviderLane, ProviderProcess
from .provider_events import bounded_exception_type
from provider_core.task_boundary import contain_task_exit
from .provider_readiness import ProviderReadiness
from .provider_startup import load_provider_configuration, load_provider_startup
from .scientific_execution import prepare_scientific_offering
from .scientific_contract import require_current_scientific_contract

_LOG = logging.getLogger(__name__)
_DISPLAY_NAME = "NMRPeak"
_DESCRIPTION = (
    "Generates candidate molecular structures from molecular formula and NMR "
    "peak-list input. License, attribution, and source details: "
    "https://numpde.github.io/nmrpeak-repro/"
)


def run_provider(config_path: Path = CONFIG_PATH) -> None:
    """Admit the frozen binding and guard legacy obligations before runtime effects."""
    configured = load_provider_configuration(config_path)
    readiness = None
    primary = None
    try:
        identity_lock = ProviderIdentityLock.acquire_volume(IDENTITY_LOCK_PATH)
        try:
            readiness = ProviderReadiness.begin()
            startup = load_provider_startup(configured)
            policy = configured.policy
            settings, provider_ref, publication = startup.settings, startup.provider_ref, startup.publication
            if provider_ref != identity_lock.provider_ref:
                raise ProviderConfigurationRejected("Selected API binding belongs to another provider identity lock")
            frozen = load_frozen_generation(
                FROZEN_ROOT, expected_frozen_generation_id=configured.frozen_generation_id,
            )
            lanes = _provider_lanes(frozen)
            if any(provider_ref != lane.generation.generation.provider_ref for lane in lanes):
                raise ProviderConfigurationRejected("Selected API binding belongs to another frozen provider generation")
            for lane in lanes:
                require_current_scientific_contract(lane.generation.result_facts)
            interpreter = InputInterpreter(
                load_openai_chat_endpoint_specs(INTERPRETER_CONFIG_DIRECTORY), policy.interpreter,
            )
            announcement = ProviderAnnouncement(_DISPLAY_NAME, _DESCRIPTION)
            _require_empty_legacy_journal(JOURNAL_PATH)
        except BaseException as cause:
            try:
                identity_lock.close()
            except BaseException as cleanup:
                if cleanup is not cause:
                    raise BaseExceptionGroup("Provider admission and identity cleanup failure", [cause, cleanup]) from None
                raise
            raise
        asyncio.run(_serve(
            policy=policy, lanes=lanes, interpreter=interpreter, settings=settings,
            provider_ref=provider_ref, publication=publication, outbox_socket=configured.outbox_socket,
            announcement=announcement, readiness=readiness, identity_lock=identity_lock,
        ))
    except BaseException as cause:
        primary = cause
        raise
    finally:
        try:
            if readiness is not None:
                readiness.close()
        except BaseException as cleanup:
            if primary is not None and cleanup is not primary:
                raise BaseExceptionGroup("Provider failure and readiness cleanup failure", [primary, cleanup]) from None
            raise


def _require_empty_legacy_journal(path):
    """Preserve retained obligations; explicit archival owns their resolution."""
    with AttemptJournalStore(path, maximum_records=10000, read_only=True) as journal:
        if journal.records():
            raise AttemptJournalStateRejected(
                "Cannot start the shared provider while legacy Attempt records remain. "
                "Inspect the journal and explicitly archive confirmed closed Attempts before restarting."
            )


async def _serve(*, policy, lanes, interpreter, settings, provider_ref, publication, outbox_socket,
                 announcement, readiness, identity_lock):
    process = None
    primary = None
    startup_stop = object()
    task = asyncio.current_task()
    signal_requested = False
    startup_stopping = False

    def stop(*_arguments):
        nonlocal signal_requested
        if signal_requested:
            return
        signal_requested = True
        if process is None:
            task.cancel(startup_stop)
        else:
            process.request_stop()

    previous = {number: signal.signal(number, stop) for number in (signal.SIGINT, signal.SIGTERM)}

    async def start_lane(lane):
        try:
            if signal_requested or startup_stopping:
                return
            lane.offering = await prepare_scientific_offering(lane.socket_path, lane.generation, policy.runner)
            if signal_requested or startup_stopping:
                return
            await lane.offering.start()
        except asyncio.CancelledError as cause:
            if signal_requested or startup_stopping or task.cancelling():
                raise
            raise BaseExceptionGroup("Scientific startup was independently cancelled", [cause]) from None
        except Exception as cause:
            lane.startup_failure = cause
            try:
                if lane.offering is not None:
                    lane.offering.withdraw(cause)
                    lane.offering.request_retirement()
                _LOG.warning("Scientific offering startup failed; offering=%s; exception_type=%s",
                             lane.analysis_offering.analysis_kind_ref, bounded_exception_type(cause))
            except BaseException as cleanup:
                raise BaseExceptionGroup("Scientific startup and independent retirement or diagnostic failure",
                                         [cause, cleanup]) from None

    try:
        clients = ProviderClients(
            settings, publication, DeliveryEndpoint(settings.identity.origin, provider_ref, Path(outbox_socket)),
            delivery_exchange_seconds=settings.http.exchange_seconds,
            delivery_retirement_seconds=settings.http.retirement_seconds,
        )
        async with asyncio.TaskGroup() as startups:
            starting = tuple(startups.create_task(contain_task_exit(start_lane, lane)) for lane in lanes)
            pending = set(starting)
            if policy.process.startup_policy == "all":
                await asyncio.gather(*starting)
                if not all(lane.available for lane in lanes):
                    raise ExceptionGroup("All-offering startup failed; no offering was announced",
                                         [lane.startup_failure for lane in lanes if lane.startup_failure is not None])
            else:
                while pending and not any(lane.available for lane in lanes):
                    _finished, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if not any(lane.available for lane in lanes):
                    raise ExceptionGroup("No configured scientific offering could start",
                                         [lane.startup_failure for lane in lanes])
            process = ProviderProcess(
                lanes=lanes, interpreter=interpreter,
                new_api=clients.new_api, new_delivery=clients.new_delivery, policy=policy.process,
                announcement=announcement,
            )
            try:
                if signal_requested:
                    process.request_stop()
                await process.run(on_ready=readiness.publish, on_unready=readiness.withdraw)
            finally:
                startup_stopping = True
                for original in starting:
                    if not original.done():
                        original.cancel(startup_stop)
    except BaseException as cause:
        primary = cause
    finally:
        failures = await _retire_runners(*(lane.offering for lane in lanes))
        settled = (all(lane.offering is None or lane.offering.retirement_confirmed for lane in lanes)
                   and (process is None or process.shutdown_ready))
        if settled:
            try:
                identity_lock.close()
            except BaseException as cleanup:
                failures.append(cleanup)
        elif not failures:
            failures.append(RuntimeError(
                "Provider work remains unsettled; identity exclusion stays with this process until it exits"
            ))
        # Unconfirmed SDK/native owners retain identity exclusion until process exit.
        for number, handler in previous.items():
            signal.signal(number, handler)
    expected_stop = (signal_requested and type(primary) is asyncio.CancelledError
                     and len(primary.args) == 1 and primary.args[0] is startup_stop
                     and task.cancelling() == 1)
    if expected_stop and not failures:
        task.uncancel()
        return
    if primary is not None or failures:
        causes = [primary] if primary is not None else []
        for lane in lanes:
            cause = lane.startup_failure
            if cause is None or cause is primary:
                continue
            if (isinstance(primary, BaseExceptionGroup)
                    and primary.subgroup(lambda member: member is cause) is not None):
                continue
            causes.append(cause)
        causes.extend(failures)
        if len(causes) == 1:
            raise causes[0]
        raise BaseExceptionGroup("Provider startup/runtime and runner retirement failures", causes) from None


async def _retire_runners(*runners):
    failures = []
    requested = []
    for runner in runners:
        if runner is not None and not runner.retirement_confirmed:
            try:
                runner.request_retirement()
            except BaseException as cause:
                failures.append(cause)
            else:
                requested.append(runner)
    for runner in requested:
        try:
            await runner.retire()
        except BaseException as cause:
            failures.append(cause)
    return failures


def _provider_lanes(frozen):
    bindings = {
        "hf": (frozen.runtime.hf, HF_SOCKET_PATH, "hello/hf.txt"),
        "chf": (frozen.runtime.chf, CHF_SOCKET_PATH, "hello/chf.txt"),
    }
    files = {file.path: file.content for file in frozen.files}
    if set(files) != {path for _, _, path in bindings.values()} | {"deployment/topology.json"}:
        raise ValueError("Frozen generation has an invalid public file inventory")
    # The frozen format retains both scientific bindings; the product declaration
    # alone selects the lanes to start and announce.
    declarations = (bindings[offering.implementation_ref] for offering in NMRPEAK_PRODUCT.offerings)
    try:
        return tuple(
            ProviderLane(generation, socket_path, AnalysisOffering(
                generation.generation.analysis_kind_ref, files[path].decode("utf-8"),
            ))
            for generation, socket_path, path in declarations
        )
    except UnicodeDecodeError as cause:
        raise ValueError("Frozen hello description is not UTF-8 text") from cause


def main() -> int:
    configure_process_logging()
    try:
        run_provider()
    except BaseException as cause:
        try:
            _LOG.error("Provider stopped unexpectedly; cleanup evidence: %s", json.dumps(
                failure_evidence(cause, describe_owner=describe_nmrpeak_failure, secrets=()), ensure_ascii=True,
            ))
        except BaseException as diagnostic:
            if diagnostic is cause:
                raise
            raise BaseExceptionGroup(
                "Provider failure and independent diagnostic failure", [cause, diagnostic],
            ) from None
        return 1
    _LOG.info("Provider stopped; local cleanup completed")
    return 0


if __name__ == "__main__":
    try:
        status = main()
    except BaseException as cause:
        raise SystemExit(1) from cause
    raise SystemExit(status)
