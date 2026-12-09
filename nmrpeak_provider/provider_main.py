"""Compose the SDK job service with the two original scientific allocations."""

import argparse
import asyncio
from collections.abc import Callable
from dataclasses import replace
from functools import partial
import json
import logging
from pathlib import Path
import signal

from provider_core.attempt_record import RecoveryScope
from provider_core.configuration import ConfigurationSnapshot
from provider_core.diagnostics import failure_evidence
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.execution import ConditionRecovery, ObservationRecovery
from provider_core.failure_collection import FailureCollector

from provider_core.job_service import (
    HostFailurePolicy,
    JobOffering,
    JobService,
    JobServicePolicy,
)

from provider_core.lifetime import ProviderLifetime
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from .analysis_session import NmrpeakAnalysisSession
from .lifecycle_lane import HF_LIFECYCLE_LANE, CHF_LIFECYCLE_LANE
from .process_logging import configure_process_logging
from .provider_config import CONFIG_PATH, LIFETIME_ROOT, HF_SOCKET_PATH, CHF_SOCKET_PATH
from .provider_diagnostics import describe_nmrpeak_failure
from .provider_startup import provider_startup_from_snapshot
from .scientific_execution import prepare_scientific_offering

_LOG = logging.getLogger(__name__)
_DISPLAY_NAME = "NMRPeak"

_DESCRIPTION = (
    "Generates candidate molecular structures from molecular formula and NMR peak-list input. "
    "License, attribution, and source details: https://numpde.github.io/nmrpeak-repro/"
)

_LANES = ((HF_LIFECYCLE_LANE, HF_SOCKET_PATH), (CHF_LIFECYCLE_LANE, CHF_SOCKET_PATH))


def _report_failure(cause, *, secrets, reporting):
    """Project original failures through the SDK before private operator logging."""

    _LOG.error(
        "Provider failure: %s",
        json.dumps(
            failure_evidence(
                cause,
                describe_owner=describe_nmrpeak_failure,
                secrets=secrets,
                reporting=reporting,
            )
        ),
    )


def _new_hello_retry_policy(api, *, retry_seconds):
    """Pace only SDK-authorized fresh announcements after settled failures."""

    def retry(failure):
        if api.can_refresh_hello(failure):
            return retry_seconds

        raise failure

    return retry


def _new_job_offering(
    lane,
    science,
    startup,
    report_failure,
    *,
    load_reporting: Callable[[], ReportingSettings]
) -> JobOffering:
    """Bind one lane to its captured SDK services and source-aware admission."""
    implementation = lane.offering.implementation_ref
    generation = startup.policy.generations[implementation]
    consumer = "lane:nmrpeak-" + implementation
    scope = RecoveryScope(startup.clients.settings.identity.origin, startup.clients.provider_ref, consumer, generation)

    def new_session():
        reporting = load_reporting()

        return NmrpeakAnalysisSession(
            science,
            startup.interpreter,
            scope,
            reporting=reporting,
            diagnostic_secrets=startup.interpreter.diagnostic_secrets,
            report_failure=partial(report_failure, reporting=reporting),
        )

    return JobOffering(
        announcement=AnalysisOffering(lane.offering.analysis_kind_ref, _DESCRIPTION),
        host=science.host,
        consumer_id=consumer,
        generation=generation,
        new_session=new_session,
        pre_start_delay_seconds=lambda: 0 if science.available else startup.policy.process.feed_seconds,
        input_pre_start_delay_seconds=startup.interpreter.prose_retry_seconds,
    )


def _new_job_service(startup, offerings, stopping, *, reporting):
    (policy, clients) = (startup.policy, startup.clients)
    process = policy.process

    service_policy = JobServicePolicy(
        feed_seconds=process.feed_seconds,
        hello_seconds=process.hello_seconds,
        observation_seconds=process.observation_seconds,
        drain_retry_seconds=process.retry_max_seconds,
        settle_seconds=process.settle_seconds,
    )

    def admission_delay(offering):
        if not offering.ready():
            return process.feed_seconds

        scope = service.scopes[offering.announcement.analysis_kind_ref]

        for owner in service.claims.live_owners():
            if owner.scope == scope:
                return process.feed_seconds

        return 0

    service = JobService(
        provider_ref=clients.provider_ref,
        offerings=tuple(
            replace(offering, pre_start_delay_seconds=partial(admission_delay, offering))
            for offering in offerings
        ),
        host_failure_policy=HostFailurePolicy.WITHDRAW,
        limits=policy.admission.limits,
        display_name=_DISPLAY_NAME,
        description=_DESCRIPTION,
        policy=service_policy,
        new_api=clients.new_api,
        new_delivery=clients.new_delivery,
        stopping=stopping,
        execution_stopping=stopping,
        allowed_job_states=frozenset({"open"}),
        delivery_retry_initial_seconds=process.feed_seconds,
        delivery_retry_max_seconds=process.retry_max_seconds,
        observation_recovery=ObservationRecovery(
            gap_seconds=process.recovery_seconds,
            backoff_max_seconds=process.retry_max_seconds,
            on_retry=JobService.retry_notice,
            on_recovered=JobService.recovery_notice,
        ),
        condition_recovery=ConditionRecovery(
            window_seconds=process.recovery_seconds,
            backoff_max_seconds=process.retry_max_seconds,
            on_retry=JobService.retry_notice,
            on_recovered=JobService.recovery_notice,
        ),
        new_hello_retry_policy=partial(
            _new_hello_retry_policy,
            retry_seconds=process.retry_max_seconds,
        ),
        on_hello_accepted=None,
        pre_start_delay_seconds=None,
        maximum_preparations=policy.admission.maximum_preparations,
        diagnostic_secrets=startup.interpreter.diagnostic_secrets,
        reporting=reporting,
    )

    return service


async def _serve(startup, *, reporting: ReportingSettings, load_reporting: Callable[[], ReportingSettings]) -> None:
    policy = startup.policy
    stopping = asyncio.Event()
    lifetime = ProviderLifetime(LIFETIME_ROOT)
    service = None
    science = []
    failures = FailureCollector(message="NMRPeak service and independent retirement failures")
    report_failure = partial(_report_failure, secrets=startup.interpreter.diagnostic_secrets)
    loop = asyncio.get_running_loop()

    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stopping.set)

    try:
        with failures.capture():
            lifetime.open()
            offerings = []

            for (lane, socket) in _LANES:
                if stopping.is_set():
                    break

                offering = await prepare_scientific_offering(socket, lane, policy.runner, reporting=reporting)

                science.append(offering)

                if stopping.is_set():
                    break

                await offering.start()

                offerings.append(
                    _new_job_offering(lane, offering, startup, report_failure, load_reporting=load_reporting)
                )

            if not stopping.is_set():
                service = _new_job_service(startup, offerings, stopping, reporting=reporting)

                await service.serve()
    finally:
        stopping.set()

        with failures.capture():
            if (service is not None) and (not service.shutdown_ready):
                raise RuntimeError("SDK service shutdown is unconfirmed; preserve existing workers and control volumes before replacement")

            for offering in science:
                with failures.capture():
                    offering.request_retirement()

            for offering in science:
                with failures.capture():
                    await offering.retire()

            if not all(offering.retirement_confirmed for offering in science):
                raise RuntimeError("NMRPeak native retirement is unconfirmed; preserve existing workers before replacement")

            lifetime.close()

        for number in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(number)

    failures.raise_if_any()


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--check-config", action="store_true")
    options = parser.parse_args(arguments)

    reporting = ReportingSettings.emergency()
    load_reporting = partial(ReportingSettings.load, options.config)
    secrets = ()

    try:
        startup_configuration = ConfigurationSnapshot.load(options.config)
        reporting = ReportingSettings.from_config(startup_configuration.document)

        configure_process_logging(reporting)
        startup = provider_startup_from_snapshot(startup_configuration)
        secrets = startup.interpreter.diagnostic_secrets

        if options.check_config:
            return 0

        asyncio.run(_serve(startup, reporting=reporting, load_reporting=load_reporting))
    except BaseException as cause:
        _report_failure(cause, secrets=secrets, reporting=reporting)

        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
