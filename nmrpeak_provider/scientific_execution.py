"""Compose SDK scientific ownership with one admitted service offering."""

import asyncio
import os
import stat
import time

from provider_core.hosting import OperationPolicy, settle_cleanup
from provider_core.process_host import ProcessExecutionHost
from provider_core.policy_defaults import policy_default
from provider_core.runner import LOCK_NAME
from provider_core.runner_session import RunnerSession

from .chf_science import ChfContribution
from .hf_science import HfContribution
from .owner_session_endpoint import open_owner_session_directory


class ScientificOffering:
    """Retain a model allocation and the service's explicit health decision."""

    def __init__(self, lane, host, deadlines):
        (self.host, self.deadlines) = (host, deadlines)
        self.lane = lane

        if lane.offering.implementation_ref == "hf":
            (self.contribution_type, self.constructor) = (HfContribution, "nmrpeak_provider.hf_science:construct_hf")
        else:
            (self.contribution_type, self.constructor) = (ChfContribution, "nmrpeak_provider.chf_science:construct_chf")

        self.hosted = None
        self.withdrawal_cause = None
        self._retirement = None
        self.retirement_observation = None

    async def start(self):
        self.hosted = await self.host.start(
            contribution_type=self.contribution_type,
            constructor=self.constructor,
            startup={},
            requirements=frozenset(),
        )

    @property
    def available(self):
        return (self.hosted is not None) and (self.withdrawal_cause is None) and (self._retirement is None)

    @property
    def retirement_requested(self):
        return (self._retirement is not None)

    @property
    def retirement_confirmed(self):
        """Native resources are gone; historical scientific-close faults may remain."""

        return (self.retirement_observation is not None) and self.retirement_observation.settled

    def withdraw(self, cause):
        """Faults conservatively withdraw this allocation; they never replace it."""

        if cause is None:
            raise ValueError("Withdrawing science requires the original fault evidence")

        if self.withdrawal_cause is None:
            self.withdrawal_cause = cause

    def operation_policy(self, phase):
        seconds = {"preparing": self.deadlines.validate_seconds, "running": self.deadlines.generate_seconds}[phase]

        return OperationPolicy(
            queue_stop_request_seconds=self.deadlines.validate_seconds,
            execution_stop_request_seconds=seconds,
            cleanup_overdue_flag_seconds=self.deadlines.close_seconds,
            reject_encoded_input_over_bytes=1048576,
            reject_encoded_result_over_bytes=1048576,
        )

    def call(self, method):
        return self.hosted.call(method=method)

    def open_analysis(self, *, reporting):
        """Reserve this Attempt's reporting snapshot with its science scope."""

        if not self.available:
            raise RuntimeError("Cannot begin science: this offering is withdrawn or retiring")

        return self.host.open_analysis(allocations=frozenset({self.hosted.allocation}), reporting=reporting)

    def request_retirement(self):
        """Retain the SDK's original request before dependent cleanup can wait."""

        if self._retirement is None:
            self._retirement = self.host.retire()

        return self._retirement

    async def retire(self):
        """Confirm resource release independently of the original cleanup failures."""

        if self.retirement_confirmed:
            return

        control = self.request_retirement()

        try:
            self.retirement_observation = await settle_cleanup(control)
        except Exception as cause:
            # The SDK join preserves interruption semantics. Its failure
            # projection must not erase the independent terminal resource fact.
            self.retirement_observation = await control.observe(after=None, wait_seconds=0)

            if (not self.retirement_observation.settled) or (not self.retirement_observation.failures):
                raise

            self.withdraw(cause)

            # Settlement is positive, but the caller still owns this original
            # failure. Session cleanup reports it through the SDK service;
            # provider shutdown collects it with other independent failures.
            raise


async def prepare_scientific_offering(
    socket_path,
    lane,
    deadlines,
    *,
    reporting,
    control_exchange_seconds=policy_default("process_host", "control_exchange_seconds"),
):
    """Retain the SDK host before startup can acquire a scientific child."""
    role = "nmrpeak_" + lane.offering.implementation_ref + "_v1"
    native = await _native_session(socket_path, role, deadlines)

    host = ProcessExecutionHost(
        session=native,
        input_bytes=1048576,
        result_bytes=1048576,
        state_values=2,
        progress_records=1,
        initialization_seconds=deadlines.ready_seconds,
        retirement_seconds=deadlines.close_seconds,
        control_exchange_seconds=control_exchange_seconds,
        load_reporting=lambda: reporting,
    )

    return ScientificOffering(lane, host, deadlines)


async def _native_session(socket_path, role, deadlines):
    deadline = time.monotonic() + deadlines.connect_seconds
    (parent, socket_name) = open_owner_session_directory(socket_path)

    try:
        try:
            endpoint = os.stat(socket_name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if (
                not stat.S_ISSOCK(endpoint.st_mode) or
                (endpoint.st_uid != os.geteuid()) or
                (stat.S_IMODE(endpoint.st_mode) != 0o600)
            ):
                raise ValueError("Cannot connect to science: endpoint must be an owner-only Unix socket")

        while True:
            remaining = deadline - time.monotonic()

            if remaining <= 0:
                raise TimeoutError("Cannot admit the scientific lifetime lock before the original connect deadline")

            try:
                descriptor = os.open(
                    LOCK_NAME,
                    os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=parent
                )
            except FileNotFoundError:
                await asyncio.sleep(min(0.01, remaining))
                continue

            try:
                observed = os.fstat(descriptor)

                if (
                    not stat.S_ISREG(observed.st_mode) or
                    (observed.st_uid != os.geteuid()) or
                    (stat.S_IMODE(observed.st_mode) != 0o600)
                ):
                    raise ValueError("Scientific lifetime lock must be an owner-only regular file")

                identity = (observed.st_dev, observed.st_ino)
            finally:
                os.close(descriptor)

            break
    finally:
        os.close(parent)

    return RunnerSession(
        socket_path,
        role=role,
        expected_lock_identity=identity,
        startup_seconds=deadlines.connect_seconds,
        retirement_seconds=deadlines.retire_seconds,
        startup_not_after=deadline,
    )
