"""Observe report custody and delivery receipts in the real installed service."""

import argparse
import asyncio
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
import time

from provider_core.analysis import AnalysisSuccess
from provider_core.attempt_record import MAX_EVIDENCE_BYTES
from provider_core.diagnostics import failure_evidence_json
from provider_core.controller import AttemptController
from provider_core.execution import AttemptExecutor
from provider_core.shared_delivery_client import SharedDeliveryClient
from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.nmrpeak_science import NmrpeakContribution
from nmrpeak_provider.provider_main import main
from nmrpeak_provider.scientific_execution import ScientificOffering


def install_probe(root, job, mode):
    root.mkdir(mode=0o700)
    execute = AttemptExecutor._execute_session
    submit = NmrpeakAnalysisSession._submit
    retire = NmrpeakAnalysisSession.retire
    shared_submit = SharedDeliveryClient.submit
    start = ScientificOffering.start
    held_failure = AttemptController.require_held_failure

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
        family = job.split(':', 1)[1].split('-', 1)[0]
        if self.result_facts.identity.runner_ref == 'nmrpeak_' + family + '_v1':
            self.constructor = 'nmrpeak_provider.qualification_fault:construct_' + family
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


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--job', required=True)
    parser.add_argument('--mode', choices=('capture-kill', 'ack-loss', 'active'), required=True)
    arguments = parser.parse_args()
    install_probe(arguments.root, arguments.job, arguments.mode)
    raise SystemExit(main())
