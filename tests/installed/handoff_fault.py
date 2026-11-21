"""Hold one captured report before retirement or delivery in the real service."""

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
from provider_core.execution import AttemptExecutor
from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.nmrpeak_science import NmrpeakContribution
from nmrpeak_provider.provider_main import main


def install_gate(root, job):
    root.mkdir(mode=0o700)
    execute = AttemptExecutor._execute_session
    submit = NmrpeakAnalysisSession._submit
    retire = NmrpeakAnalysisSession.retire

    def write(name, content):
        temporary = root / (name + '.next')
        temporary.write_bytes(content)
        temporary.replace(root / name)

    def count_submission(self, method, *args, **kwargs):
        if self._acknowledged.start.input.job_ref == job and method is NmrpeakContribution.generate:
            with (root / 'submissions.jsonl').open('a') as output:
                output.write(json.dumps({'job_ref': job,
                    'attempt_ref': self._acknowledged.admission.execution_attempt_ref}) + '\n')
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
                    'scratch_released': native.scratch_released if native is not None else False,
                }, secrets=self.interpreter.diagnostic_secrets, maximum_bytes=MAX_EVIDENCE_BYTES))

    NmrpeakAnalysisSession._submit = count_submission
    NmrpeakAnalysisSession.retire = record_retirement
    AttemptExecutor._execute_session = hold_captured_report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--job', required=True)
    arguments = parser.parse_args()
    install_gate(arguments.root, arguments.job)
    raise SystemExit(main())
