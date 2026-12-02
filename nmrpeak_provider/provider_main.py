"""Compose the SDK job service with the two original scientific allocations."""

import argparse
import asyncio
import json
import logging
from pathlib import Path
import signal

from provider_core.attempt_record import RecoveryScope
from provider_core.diagnostics import failure_evidence
from provider_core.failure_collection import FailureCollector
from provider_core.job_service import HostFailurePolicy, JobOffering, JobService
from provider_core.ownership import LiveAttemptLimits
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from .analysis_session import NmrpeakAnalysisSession
from .attempt_journal_store import AttemptJournalStateRejected, AttemptJournalStore
from .lifecycle_lane import HF_LIFECYCLE_LANE, CHF_LIFECYCLE_LANE
from .process_logging import configure_process_logging
from .provider_config import CONFIG_PATH, IDENTITY_LOCK_PATH, JOURNAL_PATH, HF_SOCKET_PATH, CHF_SOCKET_PATH
from .provider_diagnostics import describe_nmrpeak_failure
from .provider_identity_lock import ProviderIdentityLock
from .provider_startup import load_provider_startup
from .scientific_execution import prepare_scientific_offering

_LOG = logging.getLogger(__name__)
_DISPLAY_NAME = "NMRPeak"
_DESCRIPTION = ("Generates candidate molecular structures from molecular formula and NMR peak-list input. "
                "License, attribution, and source details: https://numpde.github.io/nmrpeak-repro/")
_LANES = ((HF_LIFECYCLE_LANE, HF_SOCKET_PATH), (CHF_LIFECYCLE_LANE, CHF_SOCKET_PATH))


def _require_empty_legacy_journal(path):
    """SDK delivery adoption cannot discard obligations recorded by an old image."""
    with AttemptJournalStore(path, maximum_records=10000, read_only=True) as journal:
        if journal.records():
            raise AttemptJournalStateRejected(
                "Cannot start the shared provider while legacy Attempt records remain. "
                "Use the retained old image to inspect and resolve them before restarting."
            )


async def _serve(startup):
    policy, clients = startup.policy, startup.clients
    stopping = asyncio.Event()
    identity = None
    service = None
    science = []
    failures = FailureCollector(message="NMRPeak service and independent retirement failures")
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stopping.set)
    try:
        with failures.capture():
            # Keep the original lock inode until the old deployment has retired;
            # a fresh SDK lifetime filename cannot exclude that existing owner.
            identity = ProviderIdentityLock.acquire(IDENTITY_LOCK_PATH, clients.provider_ref)
            _require_empty_legacy_journal(JOURNAL_PATH)
            offerings = []
            for lane, socket in _LANES:
                if stopping.is_set():
                    break
                implementation = lane.offering.implementation_ref
                offering = await prepare_scientific_offering(socket, lane, policy.runner)
                science.append(offering)
                await offering.start()
                generation = policy.generations[implementation]
                consumer = "lane:nmrpeak-" + implementation
                scope = RecoveryScope(clients.settings.identity.origin, clients.provider_ref, consumer, generation)
                offerings.append(JobOffering(
                    announcement=AnalysisOffering(lane.offering.analysis_kind_ref, _DESCRIPTION),
                    host=offering.host, consumer_id=consumer, generation=generation,
                    new_session=lambda offering=offering, scope=scope: NmrpeakAnalysisSession(offering, startup.interpreter, scope),
                ))
            if not stopping.is_set():
                service = JobService(
                    provider_ref=clients.provider_ref, offerings=tuple(offerings),
                    host_failure_policy=HostFailurePolicy.WITHDRAW,
                    limits=LiveAttemptLimits(2, 262144, 262144),
                    display_name=_DISPLAY_NAME, description=_DESCRIPTION, policy=policy.process,
                    new_api=clients.new_api, new_delivery=clients.new_delivery, stopping=stopping,
                )
                await service.serve()
    finally:
        stopping.set()
        for offering in science:
            with failures.capture():
                offering.request_retirement()
        for offering in science:
            with failures.capture():
                await offering.retire()
        settled = all(offering.retirement_confirmed for offering in science) and (service is None or service.shutdown_ready)
        if identity is not None:
            with failures.capture():
                if not settled:
                    raise RuntimeError("NMRPeak retirement remains unconfirmed; keep identity exclusion until process exit")
                identity.close()
        for number in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(number)
    failures.raise_if_any()


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--check-config", action="store_true")
    options = parser.parse_args(arguments)
    configure_process_logging()
    try:
        startup = load_provider_startup(options.config)
        if options.check_config:
            _require_empty_legacy_journal(JOURNAL_PATH)
            return 0
        asyncio.run(_serve(startup))
    except BaseException as cause:
        _LOG.error("Provider stopped: %s", json.dumps(failure_evidence(cause, describe_owner=describe_nmrpeak_failure, secrets=())))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
