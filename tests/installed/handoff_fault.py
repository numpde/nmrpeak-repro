"""Observe report custody and delivery receipts in the real installed service."""

import argparse
import asyncio
from base64 import b64encode
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import time

from provider_core.analysis import AnalysisSuccess
from provider_core.api import ProviderAPI
from provider_core.attempt_record import MAX_EVIDENCE_BYTES
from provider_core.diagnostics import failure_evidence_json
from provider_core.controller import AttemptController
from provider_core.process_wire import decoded_error_evidence
from provider_core.execution import AttemptExecutor
from provider_core.shared_delivery_client import SharedDeliveryClient
from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.nmrpeak_science import NmrpeakContribution
from nmrpeak_provider.provider_main import main
from nmrpeak_provider.scientific_execution import ScientificOffering
from nmrpeak_provider.provider_process import ProviderProcess
from nmrpeak_provider.provider_readiness import ProviderReadiness


def install_idle_probe(root, family):
    root.mkdir(mode=0o700)
    basis = {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
             'offsets': Path('/proc/self/timens_offsets').read_text()}
    publish = ProviderAPI.publish_hello
    withdraw = ScientificOffering.withdraw
    retire = ScientificOffering.retire
    submit = NmrpeakAnalysisSession._submit
    ready = ProviderReadiness.publish
    unready = ProviderReadiness.withdraw
    target = 'nmrpeak_' + family + '_v1'

    def record(event, **facts):
        with (root / 'idle-events.jsonl').open('a') as stream:
            stream.write(json.dumps({'event': event, 'at': time.monotonic(),
                                     'clock_basis': basis, **facts}) + '\n')

    async def acknowledge(self, **arguments):
        receipt = await publish(self, **arguments)
        allocations = {}
        for lane in arguments['owner'].lanes:
            if lane.available:
                host = lane.offering.host
                allocations[lane.generation.result_facts.identity.runner_ref] = {
                    'operation': host.session.operation, 'generation': host.session.generation,
                    'analysis_open': host.active_analysis is not None,
                    'retirement_deadline': host.native.retirement_deadline}
        record('hello_ack', kinds=[x.analysis_kind_ref for x in arguments['analysis_offerings']],
               allocations=allocations)
        return receipt

    def observe_withdrawal(self, cause):
        first = self.withdrawal_cause is None
        withdraw(self, cause)
        if first and self.result_facts.identity.runner_ref == target:
            fact = self.host.session.original_exit
            record('withdrawn', original_exit=asdict(fact) if fact is not None else None,
                   same_cause=cause is fact, operation=self.host.session.operation,
                   generation=self.host.session.generation, analysis_open=self.host.active_analysis is not None,
                   retirement_requested=self.retirement_requested,
                   retirement_deadline=self.host.native.retirement_deadline)

    async def observe_retirement(self):
        requested_at = time.monotonic()
        await retire(self)
        if self.result_facts.identity.runner_ref == target:
            native = self.host.session.retirement
            record('retired', requested_at=requested_at, operation=self.host.session.operation,
                   original_exit=asdict(self.host.session.original_exit) if self.host.session.original_exit is not None else None,
                   settled=self.retirement_observation.settled,
                   scratch_released=native.scratch_released if native is not None else None,
                   returncode=native.returncode if native is not None else None)

    def observe_submission(self, method, *arguments, **keywords):
        record('submission', runner_ref=self.offering.result_facts.identity.runner_ref,
               job_ref=self._acknowledged.start.input.job_ref,
               generation=method is NmrpeakContribution.generate)
        return submit(self, method, *arguments, **keywords)

    def publish_ready(self):
        ready(self)
        record('readiness', ready=True)

    def withdraw_ready(self):
        was_published = self._published_fd >= 0
        unready(self)
        if was_published:
            record('readiness', ready=False)

    ProviderAPI.publish_hello = acknowledge
    ScientificOffering.withdraw = observe_withdrawal
    ScientificOffering.retire = observe_retirement
    NmrpeakAnalysisSession._submit = observe_submission
    ProviderReadiness.publish = publish_ready
    ProviderReadiness.withdraw = withdraw_ready


def install_probe(root, job, mode):
    root.mkdir(mode=0o700)
    execute = AttemptExecutor._execute_session
    submit = NmrpeakAnalysisSession._submit
    retire = NmrpeakAnalysisSession.retire
    shared_submit = SharedDeliveryClient.submit
    start = ScientificOffering.start
    held_failure = AttemptController.require_held_failure
    allocation_retire = ScientificOffering.retire
    scientific_failure = NmrpeakAnalysisSession._scientific_failure
    select = ProviderProcess._select
    family = job.split(':', 1)[1].split('-', 1)[0]
    healthy = 'chf' if family == 'hf' else 'hf'
    close_root = Path('/run/nmrpeak-provider') / family / 'qualification-close'
    cleanup_offering = None

    def write(name, content):
        temporary = root / (name + '.next')
        temporary.write_bytes(content)
        temporary.replace(root / name)

    def event(name, value):
        with (root / name).open('a') as output:
            output.write(json.dumps(value) + '\n')

    def count_submission(self, method, *args, **kwargs):
        if self._acknowledged.start.input.job_ref == job and method is NmrpeakContribution.generate:
            event('submissions.jsonl', {'job_ref': job,
                  'attempt_ref': self._acknowledged.admission.execution_attempt_ref})
        return submit(self, method, *args, **kwargs)

    async def hold_captured_report(self, *args, **kwargs):
        outcome = await execute(self, *args, **kwargs)
        if self._acknowledged.start.input.job_ref != job:
            return outcome
        if (type(outcome) is not AnalysisSuccess or self._outcome is not outcome
                or self._delivery_outcome is not None or self._retirement_task is not None):
            raise AssertionError('Handoff gate did not reach captured success before retirement and delivery')
        held = {'job_ref': job, 'attempt_ref': self._acknowledged.admission.execution_attempt_ref,
                'content_base64': b64encode(outcome.content).decode(),
                'content_sha256': sha256(outcome.content).hexdigest(), 'schema_id': outcome.result_schema_id,
                'at': time.monotonic()}
        write('held.json', json.dumps(held).encode())
        async with asyncio.timeout(30):
            while not (root / 'release').exists():
                await asyncio.sleep(0.01)
        write('resumed.json', json.dumps({'at': time.monotonic()}).encode())
        return outcome

    async def record_retirement(self):
        try:
            return await retire(self)
        finally:
            if self._acknowledged is not None and self._acknowledged.start.input.job_ref == job:
                offering = self.offering
                observed = offering.retirement_observation
                native = offering.host.session.retirement
                write('retirement.json', failure_evidence_json({
                    'job_ref': job, 'attempt_ref': self._acknowledged.admission.execution_attempt_ref,
                    'observed_at': time.monotonic(),
                    'operation': offering.host.session.operation, 'available': offering.available,
                    'settled': observed.settled if observed is not None else False,
                    'failures': [{'phase': failure.phase, 'cause': failure.cause}
                                 for failure in observed.failures] if observed is not None else [],
                    'analysis_cleanup_failure': self.retirement_failure,
                    'returncode': native.returncode if native is not None else None,
                    'native_reason': native.reason if native is not None else None,
                    'original_exit': offering.host.session.original_exit.returncode
                        if offering.host.session.original_exit is not None else None,
                    'scratch_released': native.scratch_released if native is not None else False,
                }, secrets=self.interpreter.diagnostic_secrets, maximum_bytes=MAX_EVIDENCE_BYTES))

    async def observe_delivery(self, item):
        if item.job_ref != job:
            return await shared_submit(self, item)
        identity = {'job_ref': job, 'attempt_ref': item.execution_attempt_ref, 'body_sha256': item.body_sha256}
        event('delivery-events.jsonl', {'event': 'submit', **identity, 'at': time.monotonic()})
        try:
            receipt = await shared_submit(self, item)
        except Exception as cause:
            event('delivery-events.jsonl', {'event': 'failed', **identity,
                  'exception_type': type(cause).__name__, 'at': time.monotonic()})
            raise
        event('delivery-events.jsonl', {'event': 'accepted', **identity,
              'receipt': receipt, 'at': time.monotonic()})
        return receipt

    async def start_active_probe(self):
        nonlocal cleanup_offering
        if self.result_facts.identity.runner_ref == 'nmrpeak_' + family + '_v1':
            self.constructor = 'nmrpeak_provider.qualification_fault:construct_' + family
            cleanup_offering = self
        await start(self)

    def record_held_failure(self, pending, failure):
        retained = held_failure(self, pending, failure)
        if pending.input.job_ref == job:
            write('unknown.json', json.dumps({
                'job_ref': job, 'attempt_ref': retained.cause.attempt.admission.execution_attempt_ref,
                'reason_type': type(retained.cause.cause).__name__,
                'cause_type': type(retained.cause.cause.__cause__).__name__,
                'shutdown_ready': self.shutdown_ready,
            }).encode())
        return retained

    async def observe_cleanup(self):
        if self.result_facts.identity.runner_ref == 'nmrpeak_' + family + '_v1' and not self.retirement_confirmed:
            control = self.request_retirement()
            observed = await control.observe(after=None, wait_seconds=0)
            write('cleanup-requested.json', json.dumps({'operation': self.host.session.operation,
                'settled': observed.settled, 'at': time.monotonic()}).encode())
        await allocation_retire(self)

    def record_scientific_failure(self, code, message, *, cause=None):
        outcome = scientific_failure(self, code, message, cause=cause)
        if self._acknowledged.start.input.job_ref == job and self._observation is not None:
            decoded = decoded_error_evidence(self._observation.failures[0].cause)
            write('private-channel-failure.json', json.dumps({
                'job_ref': job, 'attempt_ref': self._acknowledged.admission.execution_attempt_ref,
                'wire_message': decoded.message if decoded is not None else None,
                'public_code': outcome.code, 'public_message': outcome.message, 'at': time.monotonic(),
            }).encode())
        return outcome

    async def select_after_cleanup(self, lane):
        if (lane.generation.result_facts.identity.runner_ref == 'nmrpeak_' + healthy + '_v1'
                and not (close_root / 'held.json').exists()):
            return None
        return await select(self, lane)

    async def release_after_healthy_receipt(self, item):
        receipt = await shared_submit(self, item)
        if item.job_ref == 'job:' + healthy + '-0-small-structured':
            if cleanup_offering is None or not cleanup_offering.retirement_requested:
                raise AssertionError('Healthy work preceded the original allocation cleanup request')
            control = cleanup_offering.request_retirement()
            observed = await control.observe(after=None, wait_seconds=0)
            held = json.loads((close_root / 'held.json').read_text())
            if observed.settled or (close_root / 'closed.json').exists():
                raise AssertionError('Scientific close settled before the healthy reference result')
            write('healthy-during-cleanup.json', json.dumps({'receipt': receipt, 'held': held,
                'operation': cleanup_offering.host.session.operation, 'settled': observed.settled,
                'clock_basis': {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                                'offsets': Path('/proc/self/timens_offsets').read_text()},
                'at': time.monotonic()}).encode())
            (close_root / 'release').touch()
        return receipt

    NmrpeakAnalysisSession._submit = count_submission
    if mode == 'capture-kill':
        NmrpeakAnalysisSession.retire = record_retirement
        AttemptExecutor._execute_session = hold_captured_report
    elif mode == 'ack-loss':
        SharedDeliveryClient.submit = observe_delivery
    else:
        ScientificOffering.start = start_active_probe
        NmrpeakAnalysisSession.retire = record_retirement
        AttemptController.require_held_failure = record_held_failure
        if mode == 'cleanup':
            ScientificOffering.retire = observe_cleanup
            NmrpeakAnalysisSession._scientific_failure = record_scientific_failure
            ProviderProcess._select = select_after_cleanup
            SharedDeliveryClient.submit = release_after_healthy_receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--job')
    target.add_argument('--family', choices=('hf', 'chf'))
    parser.add_argument('--mode', choices=('capture-kill', 'ack-loss', 'active', 'cleanup', 'idle'), required=True)
    arguments = parser.parse_args()
    if arguments.mode == 'idle':
        if arguments.family is None:
            parser.error('Idle-exit observation requires --family')
        install_idle_probe(arguments.root, arguments.family)
    else:
        if arguments.job is None:
            parser.error('Attempt observation requires --job')
        install_probe(arguments.root, arguments.job, arguments.mode)
    raise SystemExit(main())
