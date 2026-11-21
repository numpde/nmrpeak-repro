"""Hold one captured report before retirement or delivery in the real service."""

import argparse
import asyncio
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
import time

from provider_core.analysis import AnalysisSuccess
from provider_core.execution import AttemptExecutor
from nmrpeak_provider.analysis_session import NmrpeakAnalysisSession
from nmrpeak_provider.nmrpeak_science import NmrpeakContribution
from nmrpeak_provider.provider_main import main


def install_gate(root, job):
    root.mkdir(mode=0o700)
    execute = AttemptExecutor._execute_session
    submit = NmrpeakAnalysisSession._submit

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
        temporary = root / 'held.next'
        temporary.write_text(json.dumps(held) + '\n')
        temporary.replace(root / 'held.json')
        async with asyncio.timeout(30):
            while not (root / 'release').exists():
                await asyncio.sleep(0.01)
        (root / 'resumed.json').write_text(json.dumps({'at': time.monotonic()}) + '\n')
        return outcome

    NmrpeakAnalysisSession._submit = count_submission
    AttemptExecutor._execute_session = hold_captured_report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--job', required=True)
    arguments = parser.parse_args()
    install_gate(arguments.root, arguments.job)
    raise SystemExit(main())
